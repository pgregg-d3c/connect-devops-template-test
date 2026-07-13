"""Resource-name builder enforcing the D3Clarity naming convention.

Every resource created by the CDK, Serverless, and Artifact-Deployer layers is named
through :func:`resource_name`, guaranteeing a single, consistent prefix
(``{CLIENT_CODE}-{STAGE}-{PROJECT_NAME}``) followed by a hyphen and the
resource-specific parts. Centralizing name construction here is what lets the naming
compliance property hold for every created resource.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from common.config import TemplateConfig


def resource_name(config: TemplateConfig, *parts: str) -> str:
    """Build a D3Clarity-compliant resource name from the prefix and parts.

    The result always begins with ``config.prefix`` (``{client}-{stage}-{project}``).
    When one or more parts are supplied, they are appended after a single hyphen, joined
    to each other by single hyphens in the order given, so the name begins with the
    prefix followed by a hyphen. When no parts are supplied, the bare prefix is returned.

    Args:
        config: The validated deployment configuration supplying ``prefix``.
        *parts: Resource-specific name segments, applied in order.

    Returns:
        The fully qualified resource name (e.g. ``d3c-dev-connect-lambda-deploy``), or
        the bare prefix (e.g. ``d3c-dev-connect``) when no parts are given.
    """
    if not parts:
        return config.prefix
    return "-".join((config.prefix, *parts))
