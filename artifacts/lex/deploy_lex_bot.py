"""Idempotent deployer for the conditional minimal Lex V2 QnA bot.

The bot's only content is a single ``AMAZON.QnAIntent`` backed by Amazon Q in
Connect (Wisdom). This module is invoked by the orchestrator only when
``ENABLE_LEX_BOT`` is truthy, after the Wisdom Assistant has been provisioned, so
the resolved assistant identifier is always available when the intent is created.

Deployment proceeds in the strict dependency order required by the design: create
the bot, create its locale, create the QnA intent bound to the assistant, build the
locale, confirm the locale reached a built state, create exactly one bot version,
create exactly one bot alias, and finally associate the alias to the Connect
instance. Every step is idempotent: an existing resource matched by its
prefix-based name (or by the deterministic draft locale/version/alias) is reused
rather than duplicated.

If the locale build does not reach a built state within
:data:`LOCALE_BUILD_TIMEOUT_SECONDS`, the deployer raises :class:`LexDeployError`
identifying the locale and leaves the bot state intact so a subsequent run can
resume idempotently.
"""

from __future__ import annotations

import json
import logging
import sys
import time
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

LOCALE_BUILD_TIMEOUT_SECONDS: int = 300
LOCALE_POLL_INTERVAL_SECONDS: int = 5
RESOURCE_POLL_TIMEOUT_SECONDS: int = 120

_DRAFT_VERSION: str = "DRAFT"
_BUILT_STATUS: str = "Built"
_LOCALE_CREATING_STATUS: str = "Creating"
_LOCALE_READY_STATUSES: frozenset[str] = frozenset({"NotBuilt", "Built", "ReadyExpressTesting"})
_FAILED_LOCALE_STATUSES: frozenset[str] = frozenset({"Failed"})
_BOT_AVAILABLE_STATUS: str = "Available"
_VERSION_AVAILABLE_STATUS: str = "Available"

_TEMPLATE_PATH: Path = Path(__file__).resolve().parent / "templates" / "qna-bot.json"

_AMAZON_CONNECT_TAGS: dict[str, str] = {"AmazonConnectEnabled": "True"}


class LexDeployError(Exception):
    """Raised when the Lex bot cannot be deployed to a usable state.

    The orchestrator treats this exception as a fail-fast signal that maps to a
    non-zero process exit. Messages identify the affected resource by name or
    locale and never include credentials or personally identifiable information.
    """


def load_template(config: TemplateConfig, assistant_id: str) -> dict[str, Any]:
    """Load and render the bot template, substituting deploy-time placeholders.

    Args:
        config: The validated deployment configuration.
        assistant_id: The resolved Wisdom (Q in Connect) assistant identifier to
            bind to the QnA intent.

    Returns:
        The rendered template as a dictionary with ``${PREFIX}``,
        ``${LEX_LOCALE_ID}``, and ``${WISDOM_ASSISTANT_ID}`` resolved.
    """
    raw = _TEMPLATE_PATH.read_text(encoding="utf-8")
    rendered = (
        raw.replace("${PREFIX}", config.prefix)
        .replace("${LEX_LOCALE_ID}", config.lex_locale_id)
        .replace("${WISDOM_ASSISTANT_ID}", assistant_id)
    )
    return json.loads(rendered)


def _is_not_found(error: ClientError) -> bool:
    """Return whether a boto3 ClientError represents a missing resource.

    Args:
        error: The raised ``ClientError``.

    Returns:
        ``True`` if the error code indicates the resource does not exist.
    """
    code = error.response.get("Error", {}).get("Code", "")
    return code in ("ResourceNotFoundException", "ResourceNotFound")


def _paginate(method: Any, result_key: str, **kwargs: Any) -> list[dict[str, Any]]:
    """Aggregate a lexv2-models ``list_*`` operation that botocore cannot auto-paginate.

    The Amazon Lex Models V2 list operations expose ``nextToken`` but have no botocore
    paginator, so ``get_paginator`` raises ``OperationNotPageableError``. This helper walks
    the ``nextToken`` chain manually.

    Args:
        method: The bound boto3 client method (e.g. ``client.list_bots``).
        result_key: The response key holding the summary list (e.g. ``botSummaries``).
        **kwargs: Base keyword arguments passed to every page request.

    Returns:
        The aggregated list of summary dictionaries across all pages.
    """
    items: list[dict[str, Any]] = []
    next_token: str | None = None
    while True:
        page_kwargs = dict(kwargs)
        if next_token:
            page_kwargs["nextToken"] = next_token
        response = method(**page_kwargs)
        items.extend(response.get(result_key, []))
        next_token = response.get("nextToken")
        if not next_token:
            break
    return items


def _resolve_role_arn(config: TemplateConfig, template: dict[str, Any]) -> str:
    """Resolve the Lex V2 + Amazon Connect service-linked role ARN.

    Amazon Connect-integrated Lex V2 bots must use the AWS-managed service-linked role
    ``AWSServiceRoleForLexV2Bots_AmazonConnect_{accountId}``. This role carries the trust
    relationship and permissions Lex needs to reach the associated Amazon Q in Connect
    (Wisdom) assistant. A custom role does not grant that access, which surfaces at
    runtime as "Amazon Lex could not access your Q In Connect Assistant". The account
    identifier is taken from ``AWS_ACCOUNT_ID`` (``.env`` locally or the GitHub
    ``AWS_ACCOUNT_ID`` secret in CI) and falls back to the STS caller identity.

    Args:
        config: The validated deployment configuration (supplies the account id).
        template: The rendered bot template (unused; retained for call-site clarity).

    Returns:
        The service-linked role ARN for Lex V2 + Amazon Connect in the target account.
    """
    del template
    account_id = _resolve_account_id(config)
    return (
        f"arn:aws:iam::{account_id}:role/aws-service-role/lexv2.amazonaws.com/"
        f"AWSServiceRoleForLexV2Bots_AmazonConnect_{account_id}"
    )


def _find_bot_id(client: Any, bot_name: str) -> str | None:
    """Return the identifier of an existing bot matched by exact name.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_name: The exact bot name to match.

    Returns:
        The matching ``botId``, or ``None`` if no bot has that name.
    """
    bot_filter = {"name": "BotName", "values": [bot_name], "operator": "EQ"}
    for summary in _paginate(client.list_bots, "botSummaries", filters=[bot_filter]):
        if summary.get("botName") == bot_name:
            return summary.get("botId")
    return None


def _wait_for_bot_available(client: Any, bot_id: str) -> None:
    """Poll until a bot reaches the ``Available`` status.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier to poll.

    Raises:
        LexDeployError: If the bot does not become available within the bound.
    """
    deadline = time.monotonic() + RESOURCE_POLL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            status = client.describe_bot(botId=bot_id).get("botStatus")
        except ClientError as error:
            if not _is_not_found(error):
                raise
            time.sleep(LOCALE_POLL_INTERVAL_SECONDS)
            continue
        if status == _BOT_AVAILABLE_STATUS:
            return
        if status == "Failed":
            raise LexDeployError(f"Bot {bot_id!r} entered a Failed state during creation.")
        time.sleep(LOCALE_POLL_INTERVAL_SECONDS)
    raise LexDeployError(
        f"Bot {bot_id!r} did not become available within "
        f"{RESOURCE_POLL_TIMEOUT_SECONDS} seconds."
    )


def ensure_bot(config: TemplateConfig, template: dict[str, Any]) -> str:
    """Create-or-reuse the Lex V2 bot by its prefix-based name.

    Args:
        config: The validated deployment configuration.
        template: The rendered bot template.

    Returns:
        The resolved ``botId`` of the existing or newly created bot.
    """
    client = get_client("lexv2-models", config)
    bot_name = template.get("botName") or resource_name(config, "qna-bot")

    existing = _find_bot_id(client, bot_name)
    if existing is not None:
        return existing

    role_arn = _resolve_role_arn(config, template)
    response = client.create_bot(
        botName=bot_name,
        description=template.get("description", ""),
        roleArn=role_arn,
        dataPrivacy=template.get("dataPrivacy", {"childDirected": False}),
        idleSessionTTLInSeconds=template.get("idleSessionTTLInSeconds", 300),
        botTags=dict(_AMAZON_CONNECT_TAGS),
    )
    bot_id = response["botId"]
    _wait_for_bot_available(client, bot_id)
    return bot_id


def ensure_locale(config: TemplateConfig, bot_id: str, template: dict[str, Any]) -> None:
    """Create the draft bot locale using ``LEX_LOCALE_ID`` if it does not exist.

    The locale is created against the ``DRAFT`` bot version and left unbuilt; the
    build step is performed later by :func:`build_and_version` so the QnA intent
    can be created first.

    Args:
        config: The validated deployment configuration.
        bot_id: The bot identifier the locale belongs to.
        template: The rendered bot template containing the locale settings.
    """
    client = get_client("lexv2-models", config)
    locale = template["locale"]
    locale_id = locale["localeId"]

    try:
        client.describe_bot_locale(
            botId=bot_id, botVersion=_DRAFT_VERSION, localeId=locale_id
        )
        return
    except ClientError as error:
        if not _is_not_found(error):
            raise

    create_kwargs: dict[str, Any] = {
        "botId": bot_id,
        "botVersion": _DRAFT_VERSION,
        "localeId": locale_id,
        "nluIntentConfidenceThreshold": locale.get("nluConfidenceThreshold", 0.40),
    }
    if "voiceSettings" in locale:
        create_kwargs["voiceSettings"] = locale["voiceSettings"]
    client.create_bot_locale(**create_kwargs)
    _wait_for_locale_ready(client, bot_id, locale_id)


def _wait_for_locale_ready(client: Any, bot_id: str, locale_id: str) -> None:
    """Poll until a newly created locale leaves the ``Creating`` state.

    A freshly created bot locale transitions ``Creating`` -> ``NotBuilt`` before any
    intent can be added; creating an intent while the locale is still ``Creating`` fails
    with a ``ValidationException``. This polls until the locale reaches a ready state so
    the QnA intent can be created.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier.
        locale_id: The locale identifier being created.

    Raises:
        LexDeployError: If the locale enters a failed state, or does not leave the
            ``Creating`` state within :data:`RESOURCE_POLL_TIMEOUT_SECONDS`.
    """
    deadline = time.monotonic() + RESOURCE_POLL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        response = client.describe_bot_locale(
            botId=bot_id, botVersion=_DRAFT_VERSION, localeId=locale_id
        )
        status = response.get("botLocaleStatus")
        if status in _LOCALE_READY_STATUSES:
            return
        if status in _FAILED_LOCALE_STATUSES:
            reasons = response.get("failureReasons", [])
            raise LexDeployError(
                f"Locale {locale_id!r} for bot {bot_id!r} failed to create: {reasons}."
            )
        time.sleep(LOCALE_POLL_INTERVAL_SECONDS)

    raise LexDeployError(
        f"Locale {locale_id!r} for bot {bot_id!r} did not leave the {_LOCALE_CREATING_STATUS!r} "
        f"state within {RESOURCE_POLL_TIMEOUT_SECONDS} seconds."
    )


def _find_intent_id(client: Any, bot_id: str, locale_id: str, intent_name: str) -> str | None:
    """Return the identifier of an existing intent matched by exact name.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier.
        locale_id: The locale identifier the intent belongs to.
        intent_name: The exact intent name to match.

    Returns:
        The matching ``intentId``, or ``None`` if no intent has that name.
    """
    intent_filter = {"name": "IntentName", "values": [intent_name], "operator": "EQ"}
    summaries = _paginate(
        client.list_intents,
        "intentSummaries",
        botId=bot_id,
        botVersion=_DRAFT_VERSION,
        localeId=locale_id,
        filters=[intent_filter],
    )
    for summary in summaries:
        if summary.get("intentName") == intent_name:
            return summary.get("intentId")
    return None


def _build_qin_connect_configuration(config: TemplateConfig, assistant_id: str) -> dict[str, Any]:
    """Build the AMAZON.QInConnectIntent configuration for the resolved assistant.

    The ``AMAZON.QInConnectIntent`` built-in intent integrates the bot with an Amazon Q
    in Connect assistant. Its configuration takes the assistant ARN (not the bare id), so
    the ARN is constructed from the configured region and account when ``assistant_id`` is
    not already an ARN.

    Args:
        config: The validated deployment configuration (supplies region and account).
        assistant_id: The resolved Wisdom assistant identifier or ARN.

    Returns:
        The ``qInConnectIntentConfiguration`` dictionary for the ``create_intent`` request.
    """
    if assistant_id.startswith("arn:"):
        assistant_arn = assistant_id
    else:
        account_id = _resolve_account_id(config)
        assistant_arn = f"arn:aws:wisdom:{config.region}:{account_id}:assistant/{assistant_id}"
    return {"qInConnectAssistantConfiguration": {"assistantArn": assistant_arn}}


def ensure_qna_intent(
    config: TemplateConfig,
    bot_id: str,
    assistant_id: str,
    template: dict[str, Any],
) -> str:
    """Create-or-reuse the ``AMAZON.QInConnectIntent`` bound to the Q in Connect assistant.

    Args:
        config: The validated deployment configuration.
        bot_id: The bot identifier the intent belongs to.
        assistant_id: The resolved Wisdom assistant identifier whose ARN backs the
            Amazon Q in Connect intent.
        template: The rendered bot template containing the intent definition.

    Returns:
        The resolved ``intentId`` of the existing or newly created Q in Connect intent.
    """
    client = get_client("lexv2-models", config)
    locale_id = template["locale"]["localeId"]
    intent = template["intents"][0]
    intent_name = intent["intentName"]

    existing = _find_intent_id(client, bot_id, locale_id, intent_name)
    if existing is not None:
        return existing

    response = client.create_intent(
        botId=bot_id,
        botVersion=_DRAFT_VERSION,
        localeId=locale_id,
        intentName=intent_name,
        parentIntentSignature=intent["parentIntentSignature"],
        qInConnectIntentConfiguration=_build_qin_connect_configuration(config, assistant_id),
    )
    return response["intentId"]


def _wait_for_locale_built(client: Any, bot_id: str, locale_id: str) -> None:
    """Poll the locale build until it reaches a built state or times out.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier.
        locale_id: The locale identifier being built.

    Raises:
        LexDeployError: If the locale build fails, or does not reach a built state
            within :data:`LOCALE_BUILD_TIMEOUT_SECONDS`. The bot state is left
            intact so a subsequent run can resume idempotently.
    """
    deadline = time.monotonic() + LOCALE_BUILD_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        response = client.describe_bot_locale(
            botId=bot_id, botVersion=_DRAFT_VERSION, localeId=locale_id
        )
        status = response.get("botLocaleStatus")
        if status == _BUILT_STATUS:
            return
        if status in _FAILED_LOCALE_STATUSES:
            reasons = response.get("failureReasons", [])
            raise LexDeployError(
                f"Locale {locale_id!r} for bot {bot_id!r} failed to build: {reasons}."
            )
        time.sleep(LOCALE_POLL_INTERVAL_SECONDS)

    raise LexDeployError(
        f"Locale {locale_id!r} for bot {bot_id!r} did not reach a built state within "
        f"{LOCALE_BUILD_TIMEOUT_SECONDS} seconds; bot state preserved for idempotent resume."
    )


def _find_bot_version(client: Any, bot_id: str, locale_id: str) -> str | None:
    """Return an existing numbered bot version that includes the locale.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier.
        locale_id: The locale identifier the version must include.

    Returns:
        The first numbered (non-``DRAFT``) version identifier, or ``None``.
    """
    for summary in _paginate(client.list_bot_versions, "botVersionSummaries", botId=bot_id):
        version = summary.get("botVersion")
        if version and version != _DRAFT_VERSION:
            return version
    return None


def _wait_for_version_available(client: Any, bot_id: str, version: str) -> None:
    """Poll until a bot version reaches the ``Available`` status.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier.
        version: The numbered version to poll.

    Raises:
        LexDeployError: If the version does not become available within the bound.
    """
    deadline = time.monotonic() + RESOURCE_POLL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            status = client.describe_bot_version(botId=bot_id, botVersion=version).get("botStatus")
        except ClientError as error:
            if not _is_not_found(error):
                raise
            time.sleep(LOCALE_POLL_INTERVAL_SECONDS)
            continue
        if status == _VERSION_AVAILABLE_STATUS:
            return
        if status == "Failed":
            raise LexDeployError(f"Bot version {version!r} for bot {bot_id!r} failed.")
        time.sleep(LOCALE_POLL_INTERVAL_SECONDS)
    raise LexDeployError(
        f"Bot version {version!r} for bot {bot_id!r} did not become available within "
        f"{RESOURCE_POLL_TIMEOUT_SECONDS} seconds."
    )


def _find_bot_alias_id(client: Any, bot_id: str, alias_name: str) -> str | None:
    """Return the identifier of an existing bot alias matched by exact name.

    Args:
        client: A ``lexv2-models`` boto3 client.
        bot_id: The bot identifier.
        alias_name: The exact alias name to match.

    Returns:
        The matching ``botAliasId``, or ``None`` if no alias has that name.
    """
    for summary in _paginate(client.list_bot_aliases, "botAliasSummaries", botId=bot_id):
        if summary.get("botAliasName") == alias_name:
            return summary.get("botAliasId")
    return None


def build_and_version(config: TemplateConfig, bot_id: str) -> dict[str, str]:
    """Build the locale, confirm the built state, then create a version and alias.

    Enforces the required order: build the draft locale, confirm it reached a built
    state before creating the version, create exactly one bot version, then create
    exactly one bot alias. Each step is idempotent: an existing numbered version or
    alias is reused. On build timeout the bot state is preserved and a
    :class:`LexDeployError` is raised.

    Args:
        config: The validated deployment configuration.
        bot_id: The bot identifier to build and version.

    Returns:
        A mapping with the resolved ``version`` and ``aliasId``.
    """
    client = get_client("lexv2-models", config)
    locale_id = config.lex_locale_id

    client.build_bot_locale(botId=bot_id, botVersion=_DRAFT_VERSION, localeId=locale_id)
    _wait_for_locale_built(client, bot_id, locale_id)

    version = _find_bot_version(client, bot_id, locale_id)
    if version is None:
        response = client.create_bot_version(
            botId=bot_id,
            botVersionLocaleSpecification={locale_id: {"sourceBotVersion": _DRAFT_VERSION}},
        )
        version = response["botVersion"]
        _wait_for_version_available(client, bot_id, version)

    alias_name = resource_name(config, "qna-bot", "alias")
    alias_id = _find_bot_alias_id(client, bot_id, alias_name)
    if alias_id is None:
        response = client.create_bot_alias(
            botAliasName=alias_name,
            botId=bot_id,
            botVersion=version,
            botAliasLocaleSettings={locale_id: {"enabled": True}},
            tags=dict(_AMAZON_CONNECT_TAGS),
        )
        alias_id = response["botAliasId"]

    return {"version": version, "aliasId": alias_id}


def _resolve_connect_instance_id(config: TemplateConfig) -> str:
    """Resolve the Connect instance identifier for the bot association.

    Prefers a pinned override, then falls back to the SSM parameter published by
    the CDK layer under the prefix-based path.

    Args:
        config: The validated deployment configuration.

    Returns:
        The resolved Connect instance identifier.

    Raises:
        LexDeployError: If the instance identifier cannot be resolved.
    """
    override = config.overrides.get("CONNECT_INSTANCE_ID", "").strip()
    if override:
        return override

    path = f"/{config.prefix}/connect/instance-id"
    value = (get_ssm_parameter(config, path) or "").strip()
    if not value:
        raise LexDeployError(
            f"Connect instance id parameter {path!r} was not found or is empty; "
            "run the CDK layer first."
        )
    return value


def _resolve_account_id(config: TemplateConfig) -> str:
    """Resolve the deploying AWS account identifier.

    Args:
        config: The validated deployment configuration.

    Returns:
        The account identifier from configuration, or the caller identity account.
    """
    if config.account_id:
        return config.account_id
    sts = get_client("sts", config)
    return sts.get_caller_identity()["Account"]


def associate_bot_to_connect(config: TemplateConfig, bot_id: str, alias_id: str) -> None:
    """Associate the Lex V2 bot alias to the Connect instance.

    Amazon Connect associates Lex V2 bots through the dedicated ``AssociateBot`` API
    (not the generic integration-association API, which does not accept a ``LEX_BOT``
    type). The association is idempotent: if the alias ARN is already associated, no new
    association is created.

    Args:
        config: The validated deployment configuration.
        bot_id: The bot identifier.
        alias_id: The bot alias identifier to associate.
    """
    instance_id = _resolve_connect_instance_id(config)
    account_id = _resolve_account_id(config)
    alias_arn = (
        f"arn:aws:lex:{config.region}:{account_id}:bot-alias/{bot_id}/{alias_id}"
    )

    connect = get_client("connect", config)
    paginator = connect.get_paginator("list_bots")
    for page in paginator.paginate(InstanceId=instance_id, LexVersion="V2"):
        for bot in page.get("LexBots", []):
            lex_v2_bot = bot.get("LexV2Bot") or {}
            if lex_v2_bot.get("AliasArn") == alias_arn:
                return

    connect.associate_bot(InstanceId=instance_id, LexV2Bot={"AliasArn": alias_arn})


def _resolve_assistant_id(config: TemplateConfig, manifest: dict[str, Any]) -> str:
    """Resolve the Wisdom assistant identifier from the manifest or overrides.

    Args:
        config: The validated deployment configuration.
        manifest: The current run manifest.

    Returns:
        The resolved Wisdom assistant identifier.

    Raises:
        LexDeployError: If no assistant identifier is available (the Lex bot
            requires the Wisdom assistant).
    """
    override = config.overrides.get("WISDOM_ASSISTANT_ID", "").strip()
    if override:
        return override
    assistant_id = (manifest.get("wisdom", {}) or {}).get("assistantId", "")
    if not assistant_id:
        raise LexDeployError(
            "Wisdom assistant id is required to deploy the Lex QnA bot but was not "
            "found in the manifest or overrides; ensure the Wisdom agent is deployed first."
        )
    return assistant_id


def deploy(config: TemplateConfig, manifest: dict[str, Any]) -> dict[str, Any]:
    """Idempotently deploy the bot, QnA intent, version/alias, and Connect association.

    Steps run in the required dependency order: create the bot, create its locale,
    create the QnA intent bound to the resolved assistant, build and version the
    locale (confirming the built state before versioning), and associate the alias
    to the Connect instance.

    Args:
        config: The validated deployment configuration.
        manifest: The current run manifest, used to resolve the assistant id.

    Returns:
        A mapping of resolved Lex resource identifiers
        (``botId``, ``intentId``, ``version``, ``aliasId``).
    """
    assistant_id = _resolve_assistant_id(config, manifest)
    template = load_template(config, assistant_id)

    bot_id = ensure_bot(config, template)
    ensure_locale(config, bot_id, template)
    intent_id = ensure_qna_intent(config, bot_id, assistant_id, template)
    version_info = build_and_version(config, bot_id)
    associate_bot_to_connect(config, bot_id, version_info["aliasId"])

    return {
        "botId": bot_id,
        "intentId": intent_id,
        "version": version_info["version"],
        "aliasId": version_info["aliasId"],
    }


def main() -> int:
    """Standalone entry point for deploying the Lex QnA bot.

    Loads configuration from ``.env``, reads the local manifest, and runs
    :func:`deploy`. Exits non-zero and identifies the affected locale or resource on
    any provisioning failure (including a locale build timeout).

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
    except LexDeployError as exc:
        logger.error("Lex deploy failed: %s", exc)
        return 1

    logger.info("Lex deploy complete")
    return 0 if resolved else 1


if __name__ == "__main__":
    sys.exit(main())


def _disassociate_bot_from_connect(
    config: TemplateConfig, instance_id: str, bot_id: str, *, dry_run: bool
) -> None:
    """Remove any Connect AssociateBot links that point at this bot's aliases.

    Amazon Connect associates Lex V2 bots by alias ARN. Every association whose alias ARN
    belongs to ``bot_id`` is disassociated so the bot can be deleted cleanly. Missing
    associations (or an absent instance) are tolerated.

    Args:
        config: The validated deployment configuration.
        instance_id: The Connect instance identifier to clean associations from.
        bot_id: The Lex bot identifier whose alias associations should be removed.
        dry_run: When ``True``, log the disassociations that would occur without issuing them.
    """
    connect = get_client("connect", config)
    marker = f":bot-alias/{bot_id}/"
    try:
        paginator = connect.get_paginator("list_bots")
        for page in paginator.paginate(InstanceId=instance_id, LexVersion="V2"):
            for bot in page.get("LexBots", []):
                alias_arn = (bot.get("LexV2Bot") or {}).get("AliasArn", "")
                if marker not in alias_arn:
                    continue
                if dry_run:
                    logger.info("[dry-run] Would disassociate Lex bot alias %s", alias_arn)
                    continue
                connect.disassociate_bot(InstanceId=instance_id, LexV2Bot={"AliasArn": alias_arn})
                logger.info("Disassociated Lex bot alias from Connect: %s", alias_arn)
    except ClientError as exc:
        if _is_not_found(exc):
            return
        raise


def destroy(config: TemplateConfig, manifest: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Delete the Lex V2 QnA bot by name, after detaching it from Connect.

    The bot is matched by its prefix-based name. Connect alias associations are removed
    first, then ``delete_bot`` (with ``skipResourceInUseCheck``) tears down the bot and all
    its aliases, versions, locales, and intents in one call. A missing bot is a no-op.
    The Lex service IAM role (owned by the CDK layer) is never deleted.

    Args:
        config: The validated deployment configuration.
        manifest: The current manifest record; supplies the resolved Connect instance id.
        dry_run: When ``True``, discover and log without issuing any delete request.

    Returns:
        A map with the deleted ``botId`` (the planned deletion when ``dry_run`` is ``True``),
        or an empty map when no bot exists.
    """
    client = get_client("lexv2-models", config)
    bot_name = resource_name(config, "qna-bot")
    bot_id = _find_bot_id(client, bot_name)
    if bot_id is None:
        logger.info("Lex bot %s not found; nothing to delete.", bot_name)
        return {}

    instance_id = manifest.get("connectInstanceId") or config.overrides.get("CONNECT_INSTANCE_ID", "")
    if instance_id:
        _disassociate_bot_from_connect(config, instance_id, bot_id, dry_run=dry_run)

    if dry_run:
        logger.info("[dry-run] Would delete Lex bot %s (%s)", bot_name, bot_id)
        return {"botId": bot_id}

    try:
        client.delete_bot(botId=bot_id, skipResourceInUseCheck=True)
    except ClientError as exc:
        if _is_not_found(exc):
            return {}
        raise LexDeployError(f"Failed to delete Lex bot '{bot_name}': {exc}") from exc
    logger.info("Deleted Lex bot %s (%s)", bot_name, bot_id)
    return {"botId": bot_id}
