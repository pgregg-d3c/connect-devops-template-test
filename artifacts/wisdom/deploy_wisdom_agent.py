"""Idempotent deployer for the conditional Wisdom (Amazon Q in Connect) stack.

This module provisions the optional Amazon Q in Connect (Wisdom) Assistant, its
orchestration AI prompt, and its orchestration AI agent, gated by
``ENABLE_WISDOM_AGENT``. Every operation is idempotent (create-or-reuse, matched by
the prefix-based resource name), so re-running a deploy converges instead of creating
duplicates.

Ordering matters for safety: the assistant is associated to the Connect instance only
after the AI agent has been fully provisioned. If any earlier step fails, the assistant
is never linked to Connect, so a partially configured assistant is never made available
for contact-flow use (Requirement 5.8).

Function signatures follow the connect-template design document. Shared helpers are
imported from ``common`` (configuration, boto3 client factory, name builder, SSM reads).
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

try:
    from common.aws import get_client, get_ssm_parameter
    from common.config import TemplateConfig
    from common.naming import resource_name
except ImportError:  # pragma: no cover - support running as a standalone script
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from common.aws import get_client, get_ssm_parameter
    from common.config import TemplateConfig
    from common.naming import resource_name

logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_AGENT_TEMPLATE = _TEMPLATES_DIR / "orchestration-agent.json"
_PROMPT_TEMPLATE = _TEMPLATES_DIR / "orchestration-prompt.json"

_KMS_KEY_SSM_SUFFIX = "connect/kms-key-arn"
_INSTANCE_ID_SSM_SUFFIX = "connect/instance-id"

_RETRIEVE_TOOL_ID = "aws_service__qconnect_Retrieve"
_BUILTIN_TOOL_PREFIX = "aws_service__"

_ALLOWED_BUILTIN_TOOL_KEYS: frozenset[str] = frozenset(
    {
        "toolName",
        "toolType",
        "toolId",
        "instruction",
        "overrideInputValues",
        "outputFilters",
        "userInteractionConfiguration",
    }
)

_CONNECT_WISDOM_INTEGRATION_TYPE = "WISDOM_ASSISTANT"

_PREFERRED_MODEL_SUBSTRING = "claude-3-5-sonnet"

_DEFAULT_ORCHESTRATION_PROMPT_NAME = "SelfServiceOrchestration"
_ORCHESTRATION_PROMPT_TYPE = "ORCHESTRATION"

_DEFAULT_ORCHESTRATION_AGENT_NAME = "SelfServiceOrchestrator"
_ORCHESTRATION_AGENT_TYPE = "ORCHESTRATION"


class WisdomDeployError(Exception):
    """Raised when a Wisdom resource fails to provision.

    The message names the specific resource that failed so the orchestrator can
    surface it and exit with a non-zero status. Raising (rather than swallowing) the
    error guarantees the run stops before the assistant is linked to Connect.
    """


def _load_template(path: Path) -> dict[str, Any]:
    """Load a JSON artifact template from disk.

    Args:
        path: Absolute path to the template file.

    Returns:
        The parsed template as a dictionary.

    Raises:
        WisdomDeployError: If the template cannot be read or parsed.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WisdomDeployError(f"orchestration template {path.name} could not be loaded: {exc}")


def _substitute(value: Any, mapping: dict[str, str]) -> Any:
    """Recursively replace ``${PLACEHOLDER}`` tokens in a template structure.

    Args:
        value: A template fragment (dict, list, string, or scalar).
        mapping: Placeholder name to replacement value (without the ``${}`` wrapper).

    Returns:
        The fragment with every known placeholder substituted in place.
    """
    if isinstance(value, dict):
        return {key: _substitute(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, mapping) for item in value]
    if isinstance(value, str):
        result = value
        for placeholder, replacement in mapping.items():
            result = result.replace(f"${{{placeholder}}}", replacement)
        return result
    return value


def _account_id(config: TemplateConfig) -> str:
    """Resolve the deploying AWS account identifier.

    Prefers the value already present on the configuration; otherwise queries STS.

    Args:
        config: The validated template configuration.

    Returns:
        The 12-digit AWS account identifier.
    """
    if config.account_id:
        return config.account_id
    sts = get_client("sts", config)
    return sts.get_caller_identity()["Account"]


def _find_by_name(items: list[dict[str, Any]], name: str, id_key: str) -> str | None:
    """Return the identifier of a summary whose ``name`` matches, else ``None``.

    Args:
        items: List of resource summary dictionaries.
        name: Resource name to match exactly.
        id_key: Key holding the identifier in each summary.

    Returns:
        The matching identifier, or ``None`` when no summary matches.
    """
    for item in items:
        if item.get("name") == name:
            return item.get(id_key)
    return None


def _list_all(client: Any, method: str, result_key: str, **kwargs: Any) -> list[dict[str, Any]]:
    """Page through a paginated ``list_*`` call and aggregate the summaries.

    Args:
        client: The boto3 client exposing ``method``.
        method: The client method name (e.g. ``list_ai_prompts``).
        result_key: The response key holding the summary list.
        **kwargs: Base keyword arguments passed to every page request.

    Returns:
        The aggregated list of summary dictionaries.
    """
    out: list[dict[str, Any]] = []
    token: str | None = None
    fn = getattr(client, method)
    while True:
        page_kwargs = dict(kwargs)
        if token:
            page_kwargs["nextToken"] = token
        page = fn(**page_kwargs)
        out.extend(page.get(result_key, []))
        token = page.get("nextToken")
        if not token:
            break
    return out


def ensure_assistant(config: TemplateConfig) -> str:
    """Create-or-reuse the Q in Connect Assistant with encryption at rest.

    Encryption uses the CDK-provisioned KMS key whose ARN is published to SSM at
    ``/{prefix}/connect/kms-key-arn``. The assistant is matched for idempotency by its
    prefix-based name.

    Args:
        config: The validated template configuration.

    Returns:
        The resolved assistant identifier.

    Raises:
        WisdomDeployError: If the KMS key ARN cannot be resolved or the assistant
            cannot be created.
    """
    override = config.overrides.get("WISDOM_ASSISTANT_ID")
    if override:
        logger.info("Reusing assistant from override WISDOM_ASSISTANT_ID")
        return override

    qconnect = get_client("qconnect", config)
    name = resource_name(config, "assistant")

    existing = _list_all(qconnect, "list_assistants", "assistantSummaries")
    existing_id = _find_by_name(existing, name, "assistantId")
    if existing_id:
        logger.info("Assistant already exists, reusing it")
        return existing_id

    kms_key_arn = get_ssm_parameter(config, f"/{config.prefix}/{_KMS_KEY_SSM_SUFFIX}")
    if not kms_key_arn:
        raise WisdomDeployError(
            "assistant: KMS key ARN not found in SSM; run the CDK layer first to "
            f"publish /{config.prefix}/{_KMS_KEY_SSM_SUFFIX}"
        )

    try:
        response = qconnect.create_assistant(
            name=name,
            type="AGENT",
            serverSideEncryptionConfiguration={"kmsKeyId": kms_key_arn},
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(f"assistant: failed to create '{name}': {exc}")

    logger.info("Created Q in Connect assistant")
    return response["assistant"]["assistantId"]


def ensure_kb_association(config: TemplateConfig, assistant_id: str, kb_id: str) -> str:
    """Associate the Knowledge Base to the assistant if not already associated.

    Args:
        config: The validated template configuration.
        assistant_id: The resolved assistant identifier.
        kb_id: The Bedrock Knowledge Base identifier to associate.

    Returns:
        The resolved assistant-association identifier.

    Raises:
        WisdomDeployError: If the association cannot be created.
    """
    qconnect = get_client("qconnect", config)

    existing = _list_all(
        qconnect,
        "list_assistant_associations",
        "assistantAssociationSummaries",
        assistantId=assistant_id,
    )
    for item in existing:
        data = item.get("associationData", {}) or {}
        knowledge_base = data.get("knowledgeBaseAssociation", {}) or {}
        if knowledge_base.get("knowledgeBaseId") == kb_id:
            logger.info("Knowledge base already associated to assistant, reusing it")
            return item["assistantAssociationId"]

    try:
        response = qconnect.create_assistant_association(
            assistantId=assistant_id,
            associationType="KNOWLEDGE_BASE",
            association={"knowledgeBaseId": kb_id},
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(f"kb_association: failed to associate knowledge base: {exc}")

    logger.info("Associated knowledge base to assistant")
    return response["assistantAssociation"]["assistantAssociationId"]


def _select_prompt_model_id(
    config: TemplateConfig, qconnect: Any, assistant_id: str, ai_prompt_type: str
) -> str:
    """Select a model identifier valid for the assistant's region and prompt type.

    An explicit ``WISDOM_MODEL_ID`` override is honored verbatim. Otherwise the available
    models are discovered with the Q in Connect ``ListModels`` API, which returns only the
    models supported in the assistant's region for the given AI prompt type. The preferred
    model family (Claude 3.5 Sonnet) is chosen when present so behavior is deterministic
    and consistent across regions; otherwise the first available active model is used. This
    avoids hardcoding a region-specific model identifier, which Amazon Q in Connect rejects
    outside the regions where that exact identifier is offered.

    Args:
        config: The validated template configuration.
        qconnect: The Amazon Q in Connect boto3 client.
        assistant_id: The resolved assistant identifier whose region scopes the models.
        ai_prompt_type: The AI prompt type the model must support (e.g.
            ``SELF_SERVICE_PRE_PROCESSING``).

    Returns:
        The model identifier to use for the orchestration AI prompt.

    Raises:
        WisdomDeployError: If the available models cannot be listed, or if no active model
            supports the requested AI prompt type in the configured region.
    """
    if config.wisdom_model_id:
        logger.info("Using Wisdom model id from WISDOM_MODEL_ID override")
        return config.wisdom_model_id

    try:
        models = _list_all(
            qconnect,
            "list_models",
            "modelSummaries",
            assistantId=assistant_id,
            aiPromptType=ai_prompt_type,
            modelLifecycle="ACTIVE",
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(
            f"prompt: failed to list available models in region {config.region}: {exc}"
        )

    candidates = [model["modelId"] for model in models if model.get("modelId")]
    if not candidates:
        raise WisdomDeployError(
            f"prompt: no ACTIVE model supports AI prompt type {ai_prompt_type!r} in region "
            f"{config.region}; set WISDOM_MODEL_ID to a model available in this region."
        )

    for model_id in candidates:
        if _PREFERRED_MODEL_SUBSTRING in model_id:
            logger.info("Selected preferred Wisdom model available in region")
            return model_id

    logger.info("Preferred Wisdom model unavailable in region; selecting first active model")
    return candidates[0]


def _load_default_orchestration_prompt(
    config: TemplateConfig, qconnect: Any, assistant_id: str
) -> dict[str, Any]:
    """Return the assistant's SYSTEM default orchestration AI prompt data.

    Amazon Q in Connect ships a set of non-editable SYSTEM default AI prompts. The
    documented customization path is to copy a default prompt and use it as the starting
    point for a custom prompt. This deployer follows that path: it locates the default
    orchestration prompt (``SelfServiceOrchestration`` by name, or the first
    ``ORCHESTRATION``-typed default as a fallback) and returns its full data, including
    the service-authored ``templateConfiguration`` whose YAML is guaranteed valid for the
    assistant's region and model. Hand-writing this YAML is brittle and was the source of
    the ``Prompt is not in expected YAML format`` failure.

    Args:
        config: The validated template configuration.
        qconnect: The Amazon Q in Connect boto3 client.
        assistant_id: The resolved assistant identifier.

    Returns:
        The default orchestration prompt's data (``AIPromptData``), including ``type``,
        ``templateType``, ``apiFormat``, and ``templateConfiguration``.

    Raises:
        WisdomDeployError: If no SYSTEM default orchestration prompt is found, or it
            cannot be read.
    """
    summaries = _list_all(
        qconnect, "list_ai_prompts", "aiPromptSummaries", assistantId=assistant_id, origin="SYSTEM"
    )

    chosen_id = _find_by_name(summaries, _DEFAULT_ORCHESTRATION_PROMPT_NAME, "aiPromptId")
    if not chosen_id:
        for summary in summaries:
            if summary.get("type") == _ORCHESTRATION_PROMPT_TYPE:
                chosen_id = summary.get("aiPromptId")
                break

    if not chosen_id:
        raise WisdomDeployError(
            "prompt: no SYSTEM default orchestration prompt was found for the assistant; "
            "cannot derive a valid orchestration prompt template."
        )

    try:
        return qconnect.get_ai_prompt(assistantId=assistant_id, aiPromptId=chosen_id)["aiPrompt"]
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(
            f"prompt: failed to read the SYSTEM default orchestration prompt: {exc}"
        )


def ensure_prompt(config: TemplateConfig, assistant_id: str, template: dict[str, Any]) -> str:
    """Create-or-reuse the orchestration AI prompt and publish a version.

    A new prompt is created by cloning the SYSTEM default orchestration prompt's
    configuration (type, template type, API format, and YAML ``templateConfiguration``)
    under our prefix-based name, applying the resolved model identifier. Cloning the
    service-authored configuration avoids hand-written prompt YAML, which Amazon Q in
    Connect rejects when it does not match the expected format.

    Args:
        config: The validated template configuration.
        assistant_id: The resolved assistant identifier.
        template: The parsed orchestration-prompt template (supplies the prompt name).

    Returns:
        The prompt reference string ``'aiPromptId:version'``.

    Raises:
        WisdomDeployError: If the prompt cannot be created or versioned.
    """
    qconnect = get_client("qconnect", config)
    resolved = _substitute(template, {"PREFIX": config.prefix})
    name = resolved["name"]

    existing = _list_all(
        qconnect, "list_ai_prompts", "aiPromptSummaries", assistantId=assistant_id, origin="CUSTOMER"
    )
    prompt_id = _find_by_name(existing, name, "aiPromptId")

    if prompt_id:
        logger.info("Orchestration AI prompt already exists, reusing it")
    else:
        default_prompt = _load_default_orchestration_prompt(config, qconnect, assistant_id)
        prompt_type = default_prompt["type"]
        model_id = _select_prompt_model_id(config, qconnect, assistant_id, prompt_type)
        try:
            response = qconnect.create_ai_prompt(
                assistantId=assistant_id,
                name=name,
                type=prompt_type,
                templateType=default_prompt["templateType"],
                modelId=model_id,
                apiFormat=default_prompt["apiFormat"],
                visibilityStatus="PUBLISHED",
                templateConfiguration=default_prompt["templateConfiguration"],
            )
        except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
            raise WisdomDeployError(f"prompt: failed to create '{name}': {exc}")
        prompt_id = response["aiPrompt"]["aiPromptId"]
        logger.info("Created orchestration AI prompt from system default")

    try:
        version_response = qconnect.create_ai_prompt_version(
            assistantId=assistant_id, aiPromptId=prompt_id
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(f"prompt: failed to publish version for '{name}': {exc}")

    version = version_response["versionNumber"]
    return f"{prompt_id}:{version}"


def _prepare_tool_configurations(
    tool_configurations: list[dict[str, Any]], kb_association_id: str | None
) -> list[dict[str, Any]]:
    """Strip server-owned fields and remap the Retrieve tool's KB association.

    Built-in ``aws_service__*`` MODEL_CONTEXT_PROTOCOL tools carry server-managed
    schema fields that the create request rejects, so only the editable keys are kept
    (Requirement 5.4). The Retrieve tool's knowledge-source association IDs are remapped
    to the resolved association identifier (Requirement 5.6). When no Knowledge Base is
    associated, the Retrieve tool is dropped because it has no knowledge source to query.

    Args:
        tool_configurations: The agent template's ``toolConfigurations`` list.
        kb_association_id: The resolved KB association identifier, or ``None``.

    Returns:
        The cleaned, remapped list of tool configurations.
    """
    prepared: list[dict[str, Any]] = []

    for tool in tool_configurations:
        tool_id = tool.get("toolId", "")

        if tool_id == _RETRIEVE_TOOL_ID and not kb_association_id:
            continue

        if tool.get("toolType") == "MODEL_CONTEXT_PROTOCOL" and tool_id.startswith(
            _BUILTIN_TOOL_PREFIX
        ):
            tool = {key: val for key, val in tool.items() if key in _ALLOWED_BUILTIN_TOOL_KEYS}

        if tool_id == _RETRIEVE_TOOL_ID and kb_association_id:
            for override in tool.get("overrideInputValues", []) or []:
                if "assistantAssociationIds" not in override.get("jsonPath", ""):
                    continue
                constant = (override.get("value", {}) or {}).get("constant", {}) or {}
                if constant.get("type") == "JSON_STRING":
                    constant["value"] = json.dumps([kb_association_id])

        prepared.append(tool)

    return prepared


def _load_default_orchestration_agent_tools(
    config: TemplateConfig, qconnect: Any, assistant_id: str
) -> list[dict[str, Any]]:
    """Return the SYSTEM default orchestration agent's tool configurations.

    Amazon Q in Connect ships a default orchestration AI agent (``SelfServiceOrchestrator``)
    whose tool configurations carry the service-authored fields the create request expects,
    including the ``inputSchema`` required for ``RETURN_TO_CONTROL`` tools. Cloning these
    avoids hand-writing tool schemas, which Amazon Q in Connect rejects when incomplete.

    The configurations are read directly from the ``ListAIAgents`` summary, which includes
    them inline. ``GetAIAgent`` is intentionally not used: it raises
    ``ResourceNotFoundException`` for SYSTEM default agents.

    Args:
        config: The validated template configuration.
        qconnect: The Amazon Q in Connect boto3 client.
        assistant_id: The resolved assistant identifier.

    Returns:
        The default orchestration agent's ``toolConfigurations`` list.

    Raises:
        WisdomDeployError: If no SYSTEM default orchestration agent (with tool
            configurations) is found.
    """
    summaries = _list_all(
        qconnect, "list_ai_agents", "aiAgentSummaries", assistantId=assistant_id, origin="SYSTEM"
    )

    chosen: dict[str, Any] | None = None
    for summary in summaries:
        if summary.get("name") == _DEFAULT_ORCHESTRATION_AGENT_NAME:
            chosen = summary
            break
    if chosen is None:
        for summary in summaries:
            if summary.get("type") == _ORCHESTRATION_AGENT_TYPE:
                chosen = summary
                break

    if chosen is None:
        raise WisdomDeployError(
            "agent: no SYSTEM default orchestration agent was found for the assistant; "
            "cannot derive valid tool configurations."
        )

    agent_config = (chosen.get("configuration", {}) or {}).get(
        "orchestrationAIAgentConfiguration", {}
    ) or {}
    tool_configurations = agent_config.get("toolConfigurations", []) or []
    if not tool_configurations:
        raise WisdomDeployError(
            "agent: the SYSTEM default orchestration agent returned no tool configurations; "
            "cannot derive valid tool configurations."
        )
    return tool_configurations


def ensure_agent(
    config: TemplateConfig,
    assistant_id: str,
    prompt_ref: str,
    kb_association_id: str | None,
    template: dict[str, Any],
) -> dict[str, str]:
    """Create-or-reuse the orchestration AI agent and publish a version.

    A new agent is built from the SYSTEM default orchestration agent's tool
    configurations (so ``RETURN_TO_CONTROL`` tools carry their required ``inputSchema``),
    pointed at our custom orchestration prompt and Connect instance. Server-owned fields
    are stripped from built-in ``aws_service__*`` tools, and the Retrieve tool is remapped
    to the resolved KB association or dropped when no Knowledge Base is present.

    Args:
        config: The validated template configuration.
        assistant_id: The resolved assistant identifier.
        prompt_ref: The orchestration prompt reference ``'aiPromptId:version'``.
        kb_association_id: The resolved KB association identifier, or ``None`` when no
            Knowledge Base is present.
        template: The parsed orchestration-agent template.

    Returns:
        A mapping with keys ``aiAgentId`` and ``aiAgentArn``.

    Raises:
        WisdomDeployError: If the agent cannot be created or versioned.
    """
    qconnect = get_client("qconnect", config)
    resolved = _substitute(template, {"PREFIX": config.prefix})
    name = resolved["name"]

    existing = _list_all(
        qconnect, "list_ai_agents", "aiAgentSummaries", assistantId=assistant_id, origin="CUSTOMER"
    )
    existing_id = _find_by_name(existing, name, "aiAgentId")

    if existing_id:
        logger.info("Orchestration AI agent already exists, reusing it")
        agent_id = existing_id
        agent_arn = next(
            (item["aiAgentArn"] for item in existing if item.get("aiAgentId") == existing_id),
            "",
        )
    else:
        default_tools = _load_default_orchestration_agent_tools(config, qconnect, assistant_id)
        connect_instance_arn = (
            f"arn:aws:connect:{config.region}:{_account_id(config)}:instance/"
            f"{_resolve_instance_id(config)}"
        )
        agent_config: dict[str, Any] = {
            "orchestrationAIPromptId": prompt_ref,
            "connectInstanceArn": connect_instance_arn,
            "toolConfigurations": _prepare_tool_configurations(default_tools, kb_association_id),
        }
        try:
            response = qconnect.create_ai_agent(
                assistantId=assistant_id,
                name=name,
                type="ORCHESTRATION",
                visibilityStatus="PUBLISHED",
                configuration={"orchestrationAIAgentConfiguration": agent_config},
                description=resolved.get("description", "")[:250] or "Orchestration agent",
            )
        except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
            raise WisdomDeployError(f"agent: failed to create '{name}': {exc}")
        agent_id = response["aiAgent"]["aiAgentId"]
        agent_arn = response["aiAgent"]["aiAgentArn"]
        logger.info("Created orchestration AI agent from system default tools")

    try:
        qconnect.create_ai_agent_version(assistantId=assistant_id, aiAgentId=agent_id)
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(f"agent: failed to publish version for '{name}': {exc}")

    return {"aiAgentId": agent_id, "aiAgentArn": agent_arn}


def _resolve_instance_id(config: TemplateConfig) -> str:
    """Resolve the Connect instance identifier from override or SSM.

    Args:
        config: The validated template configuration.

    Returns:
        The Connect instance identifier.

    Raises:
        WisdomDeployError: If the instance identifier cannot be resolved.
    """
    override = config.overrides.get("CONNECT_INSTANCE_ID")
    if override:
        return override

    instance_id = get_ssm_parameter(config, f"/{config.prefix}/{_INSTANCE_ID_SSM_SUFFIX}")
    if not instance_id:
        raise WisdomDeployError(
            "connect association: Connect instance id not found in SSM; run the CDK "
            f"layer first to publish /{config.prefix}/{_INSTANCE_ID_SSM_SUFFIX}"
        )
    return instance_id


def associate_assistant_to_connect(config: TemplateConfig, assistant_id: str) -> None:
    """Create the ``WISDOM_ASSISTANT`` Connect integration association (idempotent).

    Links the assistant to the resolved Connect instance. This is the final step of the
    deploy, so the assistant only becomes available for contact-flow use once the prompt
    and agent are fully provisioned (Requirement 5.7, 5.8).

    Args:
        config: The validated template configuration.
        assistant_id: The resolved assistant identifier.

    Raises:
        WisdomDeployError: If the integration association cannot be created.
    """
    connect = get_client("connect", config)
    qconnect = get_client("qconnect", config)
    instance_id = _resolve_instance_id(config)

    existing = _list_all(
        connect,
        "list_integration_associations",
        "IntegrationAssociationSummaryList",
        InstanceId=instance_id,
        IntegrationType=_CONNECT_WISDOM_INTEGRATION_TYPE,
    )
    if existing:
        logger.info("Wisdom assistant already associated to Connect instance, skipping")
        return

    try:
        assistant_arn = qconnect.get_assistant(assistantId=assistant_id)["assistant"]["assistantArn"]
        connect.create_integration_association(
            InstanceId=instance_id,
            IntegrationType=_CONNECT_WISDOM_INTEGRATION_TYPE,
            IntegrationArn=assistant_arn,
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as a named deploy error
        raise WisdomDeployError(f"connect association: failed to link assistant: {exc}")

    logger.info("Associated Wisdom assistant to Connect instance")


def deploy(config: TemplateConfig, manifest: dict[str, Any]) -> dict[str, Any]:
    """Idempotently deploy the Assistant + prompt + agent (+ KB association if present).

    Steps run in dependency order: assistant, optional KB association, prompt, the Connect
    integration association, and finally the orchestration agent. The Connect association
    must precede agent creation because Amazon Q in Connect rejects an orchestration agent
    whose ``connectInstanceArn`` points at an instance the assistant is not yet associated
    with. The association is therefore performed as late as possible while still preceding
    the agent, so a failure in the assistant, KB, or prompt steps still never links the
    assistant to Connect.

    Args:
        config: The validated template configuration.
        manifest: The current manifest record; the ``knowledgeBase`` entry, when present,
            supplies the Knowledge Base identifier to associate.

    Returns:
        A mapping of resolved Wisdom identifiers: ``assistantId``, ``aiAgentId``,
        ``aiAgentArn``, ``promptRef``, and ``assistantAssociationId`` (when a KB is
        associated).

    Raises:
        WisdomDeployError: If any Wisdom resource fails to provision. The error names the
            failed resource for the orchestrator to surface.
    """
    agent_template = _load_template(_AGENT_TEMPLATE)
    prompt_template = _load_template(_PROMPT_TEMPLATE)

    assistant_id = ensure_assistant(config)

    kb_association_id: str | None = None
    kb_id = (manifest.get("knowledgeBase", {}) or {}).get("knowledgeBaseId")
    if kb_id:
        kb_association_id = ensure_kb_association(config, assistant_id, kb_id)

    prompt_ref = ensure_prompt(config, assistant_id, prompt_template)

    associate_assistant_to_connect(config, assistant_id)

    agent = ensure_agent(config, assistant_id, prompt_ref, kb_association_id, agent_template)

    result: dict[str, Any] = {
        "assistantId": assistant_id,
        "aiAgentId": agent["aiAgentId"],
        "aiAgentArn": agent["aiAgentArn"],
        "promptRef": prompt_ref,
    }
    if kb_association_id:
        result["assistantAssociationId"] = kb_association_id
    return result


def main() -> int:
    """Standalone entry point for deploying the Wisdom stack.

    Loads configuration from ``.env``, reads the local manifest, and runs :func:`deploy`.
    Exits non-zero and names the failed resource on any provisioning failure.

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
    except WisdomDeployError as exc:
        logger.error("Wisdom deploy failed: %s", exc)
        return 1

    logger.info("Wisdom deploy complete")
    return 0 if resolved else 1


if __name__ == "__main__":
    sys.exit(main())


def _is_not_found(error: ClientError) -> bool:
    """Return whether a ClientError indicates the target resource is already absent.

    Args:
        error: The raised boto3 client error.

    Returns:
        ``True`` if the error code marks the resource (or instance) as not found.
    """
    code = error.response.get("Error", {}).get("Code", "")
    return code in {"ResourceNotFoundException", "InstanceNotFoundException"}


def _delete_ai_agent(qconnect: Any, assistant_id: str, agent_id: str, *, dry_run: bool) -> None:
    """Delete a custom orchestration AI agent and all of its published versions.

    Args:
        qconnect: The Amazon Q in Connect boto3 client.
        assistant_id: The owning assistant identifier.
        agent_id: The AI agent identifier to delete.
        dry_run: When ``True``, log without issuing any delete request.
    """
    versions = _list_all(
        qconnect, "list_ai_agent_versions", "aiAgentVersionSummaries",
        assistantId=assistant_id, aiAgentId=agent_id,
    )
    for version in versions:
        number = version.get("versionNumber")
        if number is None:
            continue
        if dry_run:
            logger.info("[dry-run] Would delete AI agent version %s:%s", agent_id, number)
            continue
        try:
            qconnect.delete_ai_agent_version(
                assistantId=assistant_id, aiAgentId=agent_id, versionNumber=number
            )
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
    if dry_run:
        logger.info("[dry-run] Would delete orchestration AI agent %s", agent_id)
        return
    try:
        qconnect.delete_ai_agent(assistantId=assistant_id, aiAgentId=agent_id)
        logger.info("Deleted orchestration AI agent %s", agent_id)
    except ClientError as exc:
        if not _is_not_found(exc):
            raise


def _delete_ai_prompt(qconnect: Any, assistant_id: str, prompt_id: str, *, dry_run: bool) -> None:
    """Delete a custom orchestration AI prompt and all of its published versions.

    Args:
        qconnect: The Amazon Q in Connect boto3 client.
        assistant_id: The owning assistant identifier.
        prompt_id: The AI prompt identifier to delete.
        dry_run: When ``True``, log without issuing any delete request.
    """
    versions = _list_all(
        qconnect, "list_ai_prompt_versions", "aiPromptVersionSummaries",
        assistantId=assistant_id, aiPromptId=prompt_id,
    )
    for version in versions:
        number = version.get("versionNumber")
        if number is None:
            continue
        if dry_run:
            logger.info("[dry-run] Would delete AI prompt version %s:%s", prompt_id, number)
            continue
        try:
            qconnect.delete_ai_prompt_version(
                assistantId=assistant_id, aiPromptId=prompt_id, versionNumber=number
            )
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
    if dry_run:
        logger.info("[dry-run] Would delete orchestration AI prompt %s", prompt_id)
        return
    try:
        qconnect.delete_ai_prompt(assistantId=assistant_id, aiPromptId=prompt_id)
        logger.info("Deleted orchestration AI prompt %s", prompt_id)
    except ClientError as exc:
        if not _is_not_found(exc):
            raise


def _delete_connect_wisdom_association(
    config: TemplateConfig, instance_id: str, assistant_id: str | None, *, dry_run: bool
) -> None:
    """Remove the WISDOM_ASSISTANT integration association from the Connect instance.

    When the assistant still exists, only the association pointing at its ARN is removed.
    When the assistant is already gone, every WISDOM_ASSISTANT association on the instance
    is dangling and is removed. A missing instance is tolerated.

    Args:
        config: The validated deployment configuration.
        instance_id: The Connect instance identifier.
        assistant_id: The resolved assistant identifier, or ``None`` when already deleted.
        dry_run: When ``True``, log without issuing any delete request.
    """
    connect = get_client("connect", config)
    qconnect = get_client("qconnect", config)

    assistant_arn: str | None = None
    if assistant_id:
        try:
            assistant_arn = qconnect.get_assistant(assistantId=assistant_id)["assistant"][
                "assistantArn"
            ]
        except ClientError as exc:
            if not _is_not_found(exc):
                raise

    try:
        existing = _list_all(
            connect, "list_integration_associations", "IntegrationAssociationSummaryList",
            InstanceId=instance_id, IntegrationType=_CONNECT_WISDOM_INTEGRATION_TYPE,
        )
    except ClientError as exc:
        if _is_not_found(exc):
            return
        raise

    for assoc in existing:
        if assistant_arn and assoc.get("IntegrationArn") != assistant_arn:
            continue
        assoc_id = assoc.get("IntegrationAssociationId")
        if not assoc_id:
            continue
        if dry_run:
            logger.info("[dry-run] Would delete Connect Wisdom integration association %s", assoc_id)
            continue
        try:
            connect.delete_integration_association(
                InstanceId=instance_id, IntegrationAssociationId=assoc_id
            )
            logger.info("Deleted Connect Wisdom integration association %s", assoc_id)
        except ClientError as exc:
            if not _is_not_found(exc):
                raise


def destroy(config: TemplateConfig, manifest: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Tear down the Wisdom assistant and all resources this layer created.

    Deletion proceeds in reverse dependency order: the Connect WISDOM_ASSISTANT
    integration association, then the custom orchestration AI agent (and versions), the
    custom AI prompt (and versions), the assistant's associations (e.g. the Knowledge Base
    association), and finally the assistant itself. The assistant is matched by its
    prefix-based name (or the ``WISDOM_ASSISTANT_ID`` override). Every step tolerates an
    already-absent resource so re-runs converge.

    Args:
        config: The validated deployment configuration.
        manifest: The current manifest record; supplies the resolved Connect instance id.
        dry_run: When ``True``, discover and log without issuing any delete request.

    Returns:
        A map with the resolved ``assistantId`` when one was found; otherwise empty.

    Raises:
        WisdomDeployError: If a delete fails for a reason other than the resource being
            already absent.
    """
    qconnect = get_client("qconnect", config)
    assistant_name = resource_name(config, "assistant")

    assistant_id = config.overrides.get("WISDOM_ASSISTANT_ID") or _find_by_name(
        _list_all(qconnect, "list_assistants", "assistantSummaries"), assistant_name, "assistantId"
    )

    instance_id = manifest.get("connectInstanceId") or config.overrides.get("CONNECT_INSTANCE_ID")
    if instance_id:
        try:
            _delete_connect_wisdom_association(config, instance_id, assistant_id, dry_run=dry_run)
        except ClientError as exc:
            raise WisdomDeployError(f"connect association: failed to delete: {exc}")

    if not assistant_id:
        logger.info("Wisdom assistant %s not found; nothing further to delete.", assistant_name)
        return {}

    try:
        agent_name = resource_name(config, "orchestration-agent")
        agents = _list_all(
            qconnect, "list_ai_agents", "aiAgentSummaries",
            assistantId=assistant_id, origin="CUSTOMER",
        )
        agent_id = _find_by_name(agents, agent_name, "aiAgentId")
        if agent_id:
            _delete_ai_agent(qconnect, assistant_id, agent_id, dry_run=dry_run)

        prompt_name = resource_name(config, "orchestration-prompt")
        prompts = _list_all(
            qconnect, "list_ai_prompts", "aiPromptSummaries",
            assistantId=assistant_id, origin="CUSTOMER",
        )
        prompt_id = _find_by_name(prompts, prompt_name, "aiPromptId")
        if prompt_id:
            _delete_ai_prompt(qconnect, assistant_id, prompt_id, dry_run=dry_run)

        associations = _list_all(
            qconnect, "list_assistant_associations", "assistantAssociationSummaries",
            assistantId=assistant_id,
        )
        for assoc in associations:
            assoc_id = assoc.get("assistantAssociationId")
            if not assoc_id:
                continue
            if dry_run:
                logger.info("[dry-run] Would delete assistant association %s", assoc_id)
                continue
            try:
                qconnect.delete_assistant_association(
                    assistantId=assistant_id, assistantAssociationId=assoc_id
                )
            except ClientError as exc:
                if not _is_not_found(exc):
                    raise

        if dry_run:
            logger.info("[dry-run] Would delete Q in Connect assistant %s (%s)", assistant_name, assistant_id)
            return {"assistantId": assistant_id}

        qconnect.delete_assistant(assistantId=assistant_id)
        logger.info("Deleted Q in Connect assistant %s (%s)", assistant_name, assistant_id)
    except ClientError as exc:
        if _is_not_found(exc):
            return {"assistantId": assistant_id}
        raise WisdomDeployError(f"assistant teardown failed: {exc}")

    return {"assistantId": assistant_id}
