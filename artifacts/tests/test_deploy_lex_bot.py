"""Unit tests for the conditional Lex V2 QnA bot deployer.

These tests exercise ``lex.deploy_lex_bot`` without touching AWS. The ``lexv2-models``
and ``connect`` APIs are not well covered by ``moto``, so ``common.aws.get_client`` and
``common.aws.get_ssm_parameter`` (as imported into the deployer module) are replaced
with configured mocks, and ``time.sleep``/``time.monotonic`` are patched so build
polling runs instantly.

The suite asserts the behaviours required by the design:

- Ordering (Req 3.4): ``build_and_version`` and ``deploy`` create the locale, build it,
  confirm the built state, create exactly one version, then exactly one alias, in order.
- Build-state confirmation (Req 3.5): ``create_bot_version`` runs only after
  ``describe_bot_locale`` reports ``Built``.
- Timeout handling (Req 3.6): a locale that never builds raises ``LexDeployError``
  naming the locale and creates no version or alias.
- Idempotent reuse (Req 12.2): existing bot, intent, version, and alias matched by name
  are reused, not recreated.
"""

from __future__ import annotations

import itertools
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from common.config import TemplateConfig
from lex import deploy_lex_bot
from lex.deploy_lex_bot import (
    LexDeployError,
    build_and_version,
    deploy,
    ensure_bot,
    ensure_qna_intent,
)

_LEX_MODULE = "lex.deploy_lex_bot"


@pytest.fixture
def config() -> TemplateConfig:
    """Return a representative validated configuration for the Lex deployer.

    Returns:
        A ``TemplateConfig`` with Lex and Wisdom enabled and an explicit account id so
        the deployer never needs to call STS.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="111122223333",
        enable_lex_bot=True,
        enable_knowledge_base=False,
        enable_wisdom_agent=True,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
        overrides={},
    )


def _paginator_router(mapping: dict[str, list[dict[str, Any]]]):
    """Return a ``get_paginator`` side effect serving fixed pages per operation.

    Args:
        mapping: Operation name mapped to the list of pages its paginator yields.

    Returns:
        A callable suitable as ``client.get_paginator.side_effect``.
    """

    def _get(name: str) -> MagicMock:
        paginator = MagicMock()
        paginator.paginate.return_value = mapping[name]
        return paginator

    return _get


def _not_found(operation: str) -> ClientError:
    """Build a ``ResourceNotFoundException`` ClientError for the given operation."""
    return ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "missing"}},
        operation,
    )


def _make_build_version_client(
    order: list[Any],
    *,
    locale_statuses: list[str],
    version_pages: list[dict[str, Any]],
    alias_pages: list[dict[str, Any]],
) -> MagicMock:
    """Build a ``lexv2-models`` mock scoped to :func:`build_and_version`.

    Args:
        order: Shared list that records the sequence of mutating calls.
        locale_statuses: Successive ``botLocaleStatus`` values returned by
            ``describe_bot_locale`` during build polling.
        version_pages: Pages returned by the ``list_bot_versions`` paginator.
        alias_pages: Pages returned by the ``list_bot_aliases`` paginator.

    Returns:
        A configured ``MagicMock`` lex client.
    """
    client = MagicMock()

    def build_bot_locale(**_: Any) -> dict[str, Any]:
        order.append("build_locale")
        return {}

    client.build_bot_locale.side_effect = build_bot_locale

    statuses = iter(locale_statuses)

    def describe_bot_locale(**_: Any) -> dict[str, Any]:
        status = next(statuses)
        order.append(("describe_locale", status))
        return {"botLocaleStatus": status}

    client.describe_bot_locale.side_effect = describe_bot_locale

    client.list_bot_versions.return_value = version_pages[0]
    client.list_bot_aliases.return_value = alias_pages[0]

    def create_bot_version(**_: Any) -> dict[str, Any]:
        order.append("create_version")
        return {"botVersion": "1"}

    client.create_bot_version.side_effect = create_bot_version
    client.describe_bot_version.return_value = {"botStatus": "Available"}

    def create_bot_alias(**_: Any) -> dict[str, Any]:
        order.append("create_alias")
        return {"botAliasId": "ALIAS-NEW"}

    client.create_bot_alias.side_effect = create_bot_alias
    return client


def _make_full_lex_client(order: list[Any]) -> MagicMock:
    """Build a ``lexv2-models`` mock for a clean end-to-end :func:`deploy` run.

    Every list operation returns no existing resource, so each artifact is created. The
    first ``describe_bot_locale`` (the existence probe in ``ensure_locale``) reports the
    locale missing; subsequent calls (build polling) report ``Built``.

    Args:
        order: Shared list that records the sequence of mutating calls.

    Returns:
        A configured ``MagicMock`` lex client.
    """
    client = MagicMock()
    client.list_bots.return_value = {"botSummaries": []}
    client.list_intents.return_value = {"intentSummaries": []}
    client.list_bot_versions.return_value = {"botVersionSummaries": []}
    client.list_bot_aliases.return_value = {"botAliasSummaries": []}

    def create_bot(**_: Any) -> dict[str, Any]:
        order.append("create_bot")
        return {"botId": "BOT-NEW"}

    client.create_bot.side_effect = create_bot
    client.describe_bot.return_value = {"botStatus": "Available"}

    locale_calls = itertools.count()

    def describe_bot_locale(**_: Any) -> dict[str, Any]:
        call = next(locale_calls)
        if call == 0:
            raise _not_found("DescribeBotLocale")
        if call == 1:
            order.append("confirm_created")
            return {"botLocaleStatus": "NotBuilt"}
        order.append("confirm_built")
        return {"botLocaleStatus": "Built"}

    client.describe_bot_locale.side_effect = describe_bot_locale

    def create_bot_locale(**_: Any) -> dict[str, Any]:
        order.append("create_locale")
        return {}

    client.create_bot_locale.side_effect = create_bot_locale

    def create_intent(**_: Any) -> dict[str, Any]:
        order.append("create_intent")
        return {"intentId": "INTENT-NEW"}

    client.create_intent.side_effect = create_intent

    def build_bot_locale(**_: Any) -> dict[str, Any]:
        order.append("build_locale")
        return {}

    client.build_bot_locale.side_effect = build_bot_locale

    def create_bot_version(**_: Any) -> dict[str, Any]:
        order.append("create_version")
        return {"botVersion": "1"}

    client.create_bot_version.side_effect = create_bot_version
    client.describe_bot_version.return_value = {"botStatus": "Available"}

    def create_bot_alias(**_: Any) -> dict[str, Any]:
        order.append("create_alias")
        return {"botAliasId": "ALIAS-NEW"}

    client.create_bot_alias.side_effect = create_bot_alias
    return client


def _make_connect_client(order: list[Any]) -> MagicMock:
    """Build a ``connect`` mock with no existing integration associations.

    Args:
        order: Shared list that records the sequence of mutating calls.

    Returns:
        A configured ``MagicMock`` connect client.
    """
    connect = MagicMock()
    connect.get_paginator.side_effect = _paginator_router(
        {"list_bots": [{"LexBots": []}]}
    )

    def associate_bot(**_: Any) -> dict[str, Any]:
        order.append("associate")
        return {}

    connect.associate_bot.side_effect = associate_bot
    return connect


def _fake_ssm(_config: TemplateConfig, name: str) -> str | None:
    """Resolve the SSM parameters the Lex deployer reads during a run."""
    if name.endswith("/lex/service-role-arn"):
        return "arn:aws:iam::111122223333:role/d3c-dev-connect-lex"
    if name.endswith("/connect/instance-id"):
        return "11111111-1111-1111-1111-111111111111"
    return None


def _key_events(order: list[Any]) -> list[str]:
    """Reduce a recorded order list to its bare event labels."""
    return [event if isinstance(event, str) else event[0] for event in order]


@patch(f"{_LEX_MODULE}.time.sleep", return_value=None)
@patch(f"{_LEX_MODULE}.get_client")
def test_build_and_version_orders_build_confirm_version_alias(
    mock_get_client: MagicMock, _sleep: MagicMock, config: TemplateConfig
) -> None:
    """build_and_version builds, confirms built, then versions and aliases in order.

    Validates: Requirements 3.4, 3.5
    """
    order: list[Any] = []
    mock_get_client.return_value = _make_build_version_client(
        order,
        locale_statuses=["Built"],
        version_pages=[{"botVersionSummaries": []}],
        alias_pages=[{"botAliasSummaries": []}],
    )

    result = build_and_version(config, "BOT123")

    events = _key_events(order)
    assert (
        events.index("build_locale")
        < events.index("describe_locale")
        < events.index("create_version")
        < events.index("create_alias")
    )
    assert result == {"version": "1", "aliasId": "ALIAS-NEW"}


@patch(f"{_LEX_MODULE}.time.sleep", return_value=None)
@patch(f"{_LEX_MODULE}.get_client")
def test_create_version_only_after_locale_reports_built(
    mock_get_client: MagicMock, _sleep: MagicMock, config: TemplateConfig
) -> None:
    """create_bot_version runs only after a Built status is observed (Req 3.5)."""
    order: list[Any] = []
    client = _make_build_version_client(
        order,
        locale_statuses=["Building", "Building", "Built"],
        version_pages=[{"botVersionSummaries": []}],
        alias_pages=[{"botAliasSummaries": []}],
    )
    mock_get_client.return_value = client

    build_and_version(config, "BOT123")

    first_built = next(
        i for i, e in enumerate(order) if isinstance(e, tuple) and e[1] == "Built"
    )
    create_index = _key_events(order).index("create_version")
    assert create_index > first_built
    assert "create_version" not in _key_events(order)[:first_built]
    client.create_bot_version.assert_called_once()


@patch(f"{_LEX_MODULE}.time.sleep", return_value=None)
@patch(f"{_LEX_MODULE}.time.monotonic")
@patch(f"{_LEX_MODULE}.get_client")
def test_build_timeout_raises_and_preserves_state(
    mock_get_client: MagicMock,
    mock_monotonic: MagicMock,
    _sleep: MagicMock,
    config: TemplateConfig,
) -> None:
    """A locale that never builds times out, names the locale, and creates nothing.

    Validates: Requirement 3.6
    """
    mock_monotonic.side_effect = itertools.chain([0.0, 10.0], itertools.repeat(1000.0))
    order: list[Any] = []
    client = _make_build_version_client(
        order,
        locale_statuses=["Building"] * 50,
        version_pages=[{"botVersionSummaries": []}],
        alias_pages=[{"botAliasSummaries": []}],
    )
    mock_get_client.return_value = client

    with pytest.raises(LexDeployError) as excinfo:
        build_and_version(config, "BOT-STUCK")

    message = str(excinfo.value)
    assert config.lex_locale_id in message
    assert str(deploy_lex_bot.LOCALE_BUILD_TIMEOUT_SECONDS) in message
    client.create_bot_version.assert_not_called()
    client.create_bot_alias.assert_not_called()


@patch(f"{_LEX_MODULE}.time.sleep", return_value=None)
@patch(f"{_LEX_MODULE}.get_ssm_parameter", side_effect=_fake_ssm)
@patch(f"{_LEX_MODULE}.get_client")
def test_deploy_orders_full_dependency_chain(
    mock_get_client: MagicMock,
    _ssm: MagicMock,
    _sleep: MagicMock,
    config: TemplateConfig,
) -> None:
    """deploy creates bot, locale, intent, build, version, alias, association in order.

    Validates: Requirements 3.4, 3.5
    """
    order: list[Any] = []
    lex_client = _make_full_lex_client(order)
    connect_client = _make_connect_client(order)

    def route(service: str, _config: TemplateConfig) -> MagicMock:
        if service == "lexv2-models":
            return lex_client
        if service == "connect":
            return connect_client
        raise AssertionError(f"unexpected service {service!r}")

    mock_get_client.side_effect = route

    result = deploy(config, {"wisdom": {"assistantId": "ASSIST-1"}})

    events = _key_events(order)
    expected_order = [
        "create_bot",
        "create_locale",
        "confirm_created",
        "create_intent",
        "build_locale",
        "confirm_built",
        "create_version",
        "create_alias",
        "associate",
    ]
    indices = [events.index(name) for name in expected_order]
    assert indices == sorted(indices)
    assert result == {
        "botId": "BOT-NEW",
        "intentId": "INTENT-NEW",
        "version": "1",
        "aliasId": "ALIAS-NEW",
    }


@patch(f"{_LEX_MODULE}.get_client")
def test_ensure_bot_reuses_existing_bot(
    mock_get_client: MagicMock, config: TemplateConfig
) -> None:
    """An existing bot matched by name is reused, not recreated (Req 12.2)."""
    client = MagicMock()
    client.list_bots.return_value = {
        "botSummaries": [{"botName": "d3c-dev-connect-qna-bot", "botId": "EXIST"}]
    }
    mock_get_client.return_value = client

    template = {"botName": "d3c-dev-connect-qna-bot"}
    bot_id = ensure_bot(config, template)

    assert bot_id == "EXIST"
    client.create_bot.assert_not_called()


@patch(f"{_LEX_MODULE}.get_client")
def test_ensure_qna_intent_reuses_existing_intent(
    mock_get_client: MagicMock, config: TemplateConfig
) -> None:
    """An existing QnA intent matched by name is reused, not recreated (Req 12.2)."""
    client = MagicMock()
    client.list_intents.return_value = {
        "intentSummaries": [{"intentName": "QnAIntent", "intentId": "EXIST-INT"}]
    }
    mock_get_client.return_value = client

    template = {
        "locale": {"localeId": "en_US"},
        "intents": [{"intentName": "QnAIntent", "parentIntentSignature": "AMAZON.QnAIntent"}],
    }
    intent_id = ensure_qna_intent(config, "BOT123", "ASSIST-1", template)

    assert intent_id == "EXIST-INT"
    client.create_intent.assert_not_called()


@patch(f"{_LEX_MODULE}.time.sleep", return_value=None)
@patch(f"{_LEX_MODULE}.get_client")
def test_build_and_version_reuses_existing_version_and_alias(
    mock_get_client: MagicMock, _sleep: MagicMock, config: TemplateConfig
) -> None:
    """Existing version and alias are reused, not recreated (Req 12.2)."""
    order: list[Any] = []
    client = _make_build_version_client(
        order,
        locale_statuses=["Built"],
        version_pages=[{"botVersionSummaries": [{"botVersion": "1"}]}],
        alias_pages=[
            {
                "botAliasSummaries": [
                    {
                        "botAliasName": "d3c-dev-connect-qna-bot-alias",
                        "botAliasId": "EXIST-ALIAS",
                    }
                ]
            }
        ],
    )
    mock_get_client.return_value = client

    result = build_and_version(config, "BOT123")

    assert result == {"version": "1", "aliasId": "EXIST-ALIAS"}
    client.create_bot_version.assert_not_called()
    client.create_bot_alias.assert_not_called()
