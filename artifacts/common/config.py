"""Configuration loading and validation for the connect-template artifact deployer.

This module owns the in-memory representation of ``.env`` (:class:`TemplateConfig`)
and the strict loader (:func:`load_config`) that gates every AWS mutation. It also
provides a strict boolean-flag parser that never raises, so ambiguous configuration
can never silently enable or disable a conditional artifact.

Flag-dependency validation (``validate_dependencies``) and region validation
(``validate_region``) are implemented alongside this loader. ``validate_region`` first
confirms ``AWS_REGION`` matches the AWS region format, then confirms each enabled
service supports the configured region, failing fast before any AWS mutation.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_TRUTHY_VALUES: frozenset[str] = frozenset({"true", "1", "yes", "on"})

_VALID_STAGES: frozenset[str] = frozenset({"dev", "prod"})

_AWS_REGION_PATTERN: re.Pattern[str] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")

KNOWLEDGE_BASE_SUPPORTED_REGIONS: frozenset[str] = frozenset(
    {
        "us-east-1",
        "us-west-2",
        "ap-northeast-1",
        "ap-south-1",
        "ap-southeast-1",
        "ap-southeast-2",
        "ca-central-1",
        "eu-central-1",
        "eu-west-1",
        "eu-west-2",
        "eu-west-3",
    }
)

WISDOM_SUPPORTED_REGIONS: frozenset[str] = frozenset(
    {
        "us-east-1",
        "us-west-2",
        "af-south-1",
        "ap-northeast-1",
        "ap-northeast-2",
        "ap-southeast-1",
        "ap-southeast-2",
        "ca-central-1",
        "eu-central-1",
        "eu-west-2",
    }
)

_DEFAULT_REGION = "us-east-1"
_DEFAULT_LEX_LOCALE_ID = "en_US"

_OVERRIDE_KEYS: tuple[str, ...] = (
    "CONNECT_INSTANCE_ID",
    "WISDOM_ASSISTANT_ID",
    "KNOWLEDGE_BASE_ID",
    "LEX_BOT_ID",
)


class ConfigError(Exception):
    """Raised when ``.env`` configuration is missing or invalid.

    The orchestrator treats this exception as a fail-fast signal: it is raised
    before any AWS create, update, or delete request so that an invalid
    configuration never produces a partial or unusable resource set.
    """


@dataclass(frozen=True)
class TemplateConfig:
    """Validated, immutable representation of the deployment ``.env``.

    Attributes:
        client_code: Org/client identifier used in resource names (e.g. ``d3c``).
        project_name: Project identifier used in resource names (e.g. ``connect``).
        stage: Deployment environment, one of ``dev`` or ``prod``.
        region: Single AWS region applied to every layer.
        account_id: Target AWS account identifier; may be empty for local runs.
        enable_lex_bot: Whether the conditional Lex V2 QnA bot is deployed.
        enable_knowledge_base: Whether the conditional Bedrock Knowledge Base is deployed.
        enable_wisdom_agent: Whether the conditional Wisdom Assistant + agent is deployed.
        enable_contact_flows: Whether conditional contact flows are imported.
        lex_locale_id: Locale used when building the Lex bot (e.g. ``en_US``).
        bedrock_embedding_model_arn: Embedding model ARN for the KB vector index.
        wisdom_model_id: Optional explicit model identifier for the Wisdom orchestration
            AI prompt (``WISDOM_MODEL_ID``). When empty, the deployer auto-selects an
            available model for the assistant's region via the Q in Connect ListModels API.
        overrides: Optional pinned resource IDs that bypass name-based discovery.
    """

    client_code: str
    project_name: str
    stage: str
    region: str
    account_id: str
    enable_lex_bot: bool
    enable_knowledge_base: bool
    enable_wisdom_agent: bool
    enable_contact_flows: bool
    lex_locale_id: str
    bedrock_embedding_model_arn: str
    wisdom_model_id: str = ""
    overrides: dict[str, str] = field(default_factory=dict)

    @property
    def prefix(self) -> str:
        """Return the D3Clarity resource-name prefix.

        Returns:
            The prefix ``{CLIENT_CODE}-{STAGE}-{PROJECT_NAME}`` (e.g. ``d3c-dev-connect``),
            joining the three components with single hyphen characters in that exact order.
        """
        return f"{self.client_code}-{self.stage}-{self.project_name}"


def resolve_wisdom_model_id(region: str, explicit_model_id: str | None = None) -> str:
    """Return the explicit Wisdom orchestration model identifier, if any.

    A model identifier cannot be reliably derived from the region alone, because Amazon
    Q in Connect accepts a different, region-specific set of model identifiers than
    general Amazon Bedrock availability. When ``WISDOM_MODEL_ID`` is set it is honored
    verbatim, so any region or future model can be targeted without code changes. When it
    is unset, an empty string is returned and the deployer auto-selects an available
    model for the assistant's region at deploy time via the Q in Connect ListModels API.

    Args:
        region: The configured ``AWS_REGION`` value (unused; retained for call-site
            clarity and forward compatibility).
        explicit_model_id: The raw ``WISDOM_MODEL_ID`` value, or ``None`` when unset.

    Returns:
        The trimmed explicit model identifier, or an empty string when none is set.
    """
    del region
    return (explicit_model_id or "").strip()


def parse_bool(value: str | None) -> bool:
    """Parse a flag value strictly into a boolean.

    The value is trimmed of leading and trailing whitespace and lowercased before
    comparison. Only ``true``, ``1``, ``yes``, or ``on`` (in any letter case) are
    interpreted as ``True``. An unset, empty, whitespace-only, or any other value is
    interpreted as ``False``. This function is total: it always returns a deterministic
    boolean and never raises.

    Args:
        value: The raw flag value, or ``None`` when the flag is unset.

    Returns:
        ``True`` if the trimmed, lowercased value is a recognized truthy token;
        otherwise ``False``.
    """
    if value is None:
        return False
    return value.strip().lower() in _TRUTHY_VALUES


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse a ``.env`` file into a mapping of keys to raw string values.

    Performs minimal dotenv parsing: blank lines and ``#`` comment lines are skipped,
    an optional leading ``export`` is removed, keys and values are trimmed, and a single
    matching pair of surrounding quotes is stripped from the value.

    Args:
        env_path: Path to the ``.env`` file to parse.

    Returns:
        A mapping of environment variable names to their raw string values. Returns an
        empty mapping if the file does not exist.
    """
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _resolve(key: str, file_values: dict[str, str]) -> str | None:
    """Resolve a single configuration value.

    Process environment variables take precedence over ``.env`` file values so that CI
    (which materializes the run configuration from Environment-scoped variables) is
    authoritative, while the ``.env`` file supplies local defaults.

    Args:
        key: The environment variable name to resolve.
        file_values: Values parsed from the ``.env`` file.

    Returns:
        The resolved raw value, or ``None`` if the key is set in neither source.
    """
    if key in os.environ:
        return os.environ[key]
    return file_values.get(key)


def load_config(env_path: Path | None = None) -> TemplateConfig:
    """Load and validate ``.env`` into a :class:`TemplateConfig`.

    Process environment variables override ``.env`` file values. Flags are parsed
    strictly via :func:`parse_bool`. Validation fails fast with :class:`ConfigError`
    before any AWS call when required naming inputs are missing or the stage is invalid.

    Args:
        env_path: Optional path to the ``.env`` file. When ``None``, configuration is
            read from process environment variables only.

    Returns:
        A fully populated, immutable :class:`TemplateConfig`.

    Raises:
        ConfigError: If ``CLIENT_CODE`` or ``PROJECT_NAME`` is unset or empty, or if
            ``STAGE`` resolves to a value other than ``dev`` or ``prod``.
    """
    file_values = _parse_env_file(env_path) if env_path is not None else {}

    client_code = (_resolve("CLIENT_CODE", file_values) or "").strip()
    project_name = (_resolve("PROJECT_NAME", file_values) or "").strip()
    stage = (_resolve("STAGE", file_values) or "").strip()

    if not client_code:
        raise ConfigError("CLIENT_CODE is required but was unset or empty.")
    if not project_name:
        raise ConfigError("PROJECT_NAME is required but was unset or empty.")
    if stage not in _VALID_STAGES:
        raise ConfigError(f"STAGE must be one of 'dev' or 'prod', got {stage!r}.")

    region = (_resolve("AWS_REGION", file_values) or _DEFAULT_REGION).strip()
    account_id = (_resolve("AWS_ACCOUNT_ID", file_values) or "").strip()
    lex_locale_id = (_resolve("LEX_LOCALE_ID", file_values) or _DEFAULT_LEX_LOCALE_ID).strip()
    bedrock_embedding_model_arn = (
        _resolve("BEDROCK_EMBEDDING_MODEL_ARN", file_values) or ""
    ).strip()
    wisdom_model_id = resolve_wisdom_model_id(region, _resolve("WISDOM_MODEL_ID", file_values))

    overrides: dict[str, str] = {}
    for key in _OVERRIDE_KEYS:
        value = (_resolve(key, file_values) or "").strip()
        if value:
            overrides[key] = value

    return TemplateConfig(
        client_code=client_code,
        project_name=project_name,
        stage=stage,
        region=region,
        account_id=account_id,
        enable_lex_bot=parse_bool(_resolve("ENABLE_LEX_BOT", file_values)),
        enable_knowledge_base=parse_bool(_resolve("ENABLE_KNOWLEDGE_BASE", file_values)),
        enable_wisdom_agent=parse_bool(_resolve("ENABLE_WISDOM_AGENT", file_values)),
        enable_contact_flows=parse_bool(_resolve("ENABLE_CONTACT_FLOWS", file_values)),
        lex_locale_id=lex_locale_id,
        bedrock_embedding_model_arn=bedrock_embedding_model_arn,
        wisdom_model_id=wisdom_model_id,
        overrides=overrides,
    )


def validate_dependencies(config: TemplateConfig) -> None:
    """Validate flag combinations before any AWS mutation.

    The only conditional artifact with a hard flag dependency is the Lex V2 QnA bot:
    its sole content is an ``AMAZON.QnAIntent`` backed by the Wisdom Assistant, so
    ``ENABLE_LEX_BOT`` requires ``ENABLE_WISDOM_AGENT``. This check must run before the
    orchestrator invokes any deployer and before any create, update, or delete request
    is issued to AWS, so that an invalid combination never produces a partial or
    unusable resource set.

    All-false and ``ENABLE_LEX_BOT`` + ``ENABLE_WISDOM_AGENT`` both-true combinations
    pass. The Knowledge-Base-without-Wisdom combination is intentionally allowed here;
    the orchestrator emits an informational warning for that case elsewhere.

    Args:
        config: The validated configuration whose flags are checked.

    Returns:
        ``None`` when the flag combination is valid.

    Raises:
        ConfigError: If ``ENABLE_LEX_BOT`` is truthy while ``ENABLE_WISDOM_AGENT`` is
            not truthy. The message names both ``ENABLE_LEX_BOT`` and
            ``ENABLE_WISDOM_AGENT`` and states that ``ENABLE_LEX_BOT`` requires
            ``ENABLE_WISDOM_AGENT``.
    """
    if config.enable_lex_bot and not config.enable_wisdom_agent:
        raise ConfigError(
            "ENABLE_LEX_BOT requires ENABLE_WISDOM_AGENT: the Lex bot's only content is "
            "a QnA intent backed by the Wisdom Assistant. Set ENABLE_WISDOM_AGENT to a "
            "truthy value or disable ENABLE_LEX_BOT."
        )


def validate_region_format(region: str) -> None:
    """Validate that a region string matches the AWS region format.

    A valid region is one or more lowercase alphanumeric segments separated by single
    hyphen characters (for example ``us-east-1``). This check halts the deployment
    before any resource is provisioned when the value does not match, leaving existing
    configuration unchanged.

    Args:
        region: The ``AWS_REGION`` value to validate.

    Returns:
        ``None`` when the region matches the expected format.

    Raises:
        ConfigError: If ``region`` does not match the AWS region format. The message
            indicates that the region value is invalid.
    """
    if not _AWS_REGION_PATTERN.fullmatch(region):
        raise ConfigError(
            f"AWS_REGION value {region!r} is invalid: it must consist of lowercase "
            "alphanumeric segments separated by hyphens (for example 'us-east-1')."
        )


def validate_region(config: TemplateConfig) -> None:
    """Validate the configured region before any AWS mutation.

    This runs two checks in order. First, ``AWS_REGION`` must match the AWS region
    format; an invalid format halts the deployment before provisioning. Second, each
    enabled service that has a supported-region list is evaluated independently: if the
    configured region is excluded from the supported-region list of an enabled service,
    that service is recorded as offending. ``ENABLE_KNOWLEDGE_BASE`` is checked against
    :data:`KNOWLEDGE_BASE_SUPPORTED_REGIONS` and ``ENABLE_WISDOM_AGENT`` against
    :data:`WISDOM_SUPPORTED_REGIONS`. When at least one enabled service excludes the
    region, a single error is raised that states the ``AWS_REGION`` value and names
    every offending service. This check must run before the orchestrator invokes any
    deployer and before any create, update, or delete request is issued to AWS.

    Args:
        config: The validated configuration whose region and flags are checked.

    Returns:
        ``None`` when the region format is valid and every enabled service supports the
        configured region.

    Raises:
        ConfigError: If ``AWS_REGION`` does not match the AWS region format, or if the
            configured region is excluded from the supported-region list of one or more
            enabled services. The region-support message states the ``AWS_REGION`` value
            and names every offending service.
    """
    validate_region_format(config.region)

    offending_services: list[str] = []
    if config.enable_knowledge_base and config.region not in KNOWLEDGE_BASE_SUPPORTED_REGIONS:
        offending_services.append("ENABLE_KNOWLEDGE_BASE")
    if config.enable_wisdom_agent and config.region not in WISDOM_SUPPORTED_REGIONS:
        offending_services.append("ENABLE_WISDOM_AGENT")

    if offending_services:
        services = ", ".join(offending_services)
        raise ConfigError(
            f"AWS_REGION {config.region!r} is not supported by the following enabled "
            f"service(s): {services}. Choose a region supported by every enabled service."
        )
