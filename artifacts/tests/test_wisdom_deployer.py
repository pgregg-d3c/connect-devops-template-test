"""Unit tests for the conditional Wisdom (Amazon Q in Connect) deployer.

These tests exercise ``wisdom.deploy_wisdom_agent`` in isolation. Amazon Q in Connect
(``qconnect``) and ``connect`` are not well covered by ``moto``, so the AWS client
factory (``get_client``) and the SSM reader (``get_ssm_parameter``) are patched in the
module namespace to return ``unittest.mock`` doubles. ``TemplateConfig`` is constructed
directly rather than loaded from ``.env``.

Coverage maps to the design's acceptance criteria:
    * Requirement 5.3 -- encryption at rest using the CDK-provisioned KMS key.
    * Requirement 5.4 -- server-owned field stripping on built-in ``aws_service__*`` tools.
    * Requirement 5.6 -- Retrieve tool KB-association remap (and drop when absent).
    * Requirement 5.8 -- failure cleanup: the assistant is never linked to Connect when an
      earlier provisioning step fails.
Idempotent reuse (Requirement 12.2) is also covered for the assistant, prompt, and agent.
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

import pytest

from common.config import TemplateConfig
from wisdom import deploy_wisdom_agent as wd
from wisdom.deploy_wisdom_agent import (
    WisdomDeployError,
    _prepare_tool_configurations,
    deploy,
    ensure_agent,
    ensure_assistant,
    ensure_prompt,
)

_KMS_KEY_ARN = "arn:aws:kms:us-east-1:123456789012:key/abcd-1234"
_INSTANCE_ID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def config() -> TemplateConfig:
    """Return a Wisdom-enabled ``TemplateConfig`` for ``d3c-dev-connect``."""
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="123456789012",
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=True,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
        overrides={},
    )


def _fake_ssm(_config: TemplateConfig, name: str) -> str | None:
    """Resolve the KMS key ARN and Connect instance id like the published SSM params."""
    if name.endswith("connect/kms-key-arn"):
        return _KMS_KEY_ARN
    if name.endswith("connect/instance-id"):
        return _INSTANCE_ID
    return None


_SYSTEM_ORCHESTRATION_PROMPT = {
    "name": "SelfServiceOrchestration",
    "aiPromptId": "sys-orch-1",
    "type": "ORCHESTRATION",
}

_DEFAULT_PROMPT_DATA = {
    "type": "ORCHESTRATION",
    "templateType": "TEXT",
    "apiFormat": "MESSAGES",
    "templateConfiguration": {
        "textFullAIPromptEditTemplateConfiguration": {"text": "system: orchestrate"}
    },
}


def _list_ai_prompts_side_effect(**kwargs: Any) -> dict[str, Any]:
    """Return the SYSTEM default orchestration prompt for SYSTEM, else no CUSTOMER prompts."""
    if kwargs.get("origin") == "SYSTEM":
        return {"aiPromptSummaries": [_SYSTEM_ORCHESTRATION_PROMPT]}
    return {"aiPromptSummaries": []}


_SYSTEM_ORCHESTRATION_AGENT = {
    "name": "SelfServiceOrchestrator",
    "aiAgentId": "sys-agent-1",
    "type": "ORCHESTRATION",
    "configuration": {
        "orchestrationAIAgentConfiguration": {
            "toolConfigurations": [
                {
                    "toolName": "Complete",
                    "toolType": "RETURN_TO_CONTROL",
                    "toolId": "Complete",
                    "inputSchema": {"json": {"type": "object", "properties": {}}},
                },
                {
                    "toolName": "Escalate",
                    "toolType": "RETURN_TO_CONTROL",
                    "toolId": "Escalate",
                    "inputSchema": {"json": {"type": "object", "properties": {}}},
                },
            ]
        }
    },
}


def _list_ai_agents_side_effect(**kwargs: Any) -> dict[str, Any]:
    """Return the SYSTEM default orchestration agent for SYSTEM, else no CUSTOMER agents."""
    if kwargs.get("origin") == "SYSTEM":
        return {"aiAgentSummaries": [_SYSTEM_ORCHESTRATION_AGENT]}
    return {"aiAgentSummaries": []}


def _builtin_retrieve_tool(*, with_server_fields: bool = True) -> dict[str, Any]:
    """Build a built-in Retrieve MCP tool, optionally with server-owned fields."""
    tool: dict[str, Any] = {
        "toolName": "Retrieve",
        "toolType": "MODEL_CONTEXT_PROTOCOL",
        "toolId": "aws_service__qconnect_Retrieve",
        "instruction": {"instruction": "Search the knowledge base.", "examples": []},
        "overrideInputValues": [
            {
                "jsonPath": "$.retrievalConfiguration.knowledgeSource.assistantAssociationIds",
                "value": {
                    "constant": {"type": "JSON_STRING", "value": '["${KB_ASSOCIATION_ID}"]'}
                },
            }
        ],
    }
    if with_server_fields:
        tool["inputSchema"] = {"properties": {"query": {"type": "string"}}}
        tool["outputSchema"] = {"properties": {"results": {"type": "array"}}}
        tool["mcpServerConfiguration"] = {"serverArn": "arn:aws:qconnect:::server/retrieve"}
        tool["createdTime"] = "2024-01-01T00:00:00Z"
    return tool


def _return_to_control_tool() -> dict[str, Any]:
    """Build a non-built-in RETURN_TO_CONTROL tool that must never be stripped."""
    return {
        "toolName": "Complete",
        "toolType": "RETURN_TO_CONTROL",
        "toolId": "Complete",
        "instruction": {"instruction": "Mark complete.", "examples": []},
        "customField": "preserve-me",
    }


# --- Requirement 5.4: server-owned field stripping ---------------------------------


def test_prepare_strips_server_owned_fields_from_builtin_tool() -> None:
    """Built-in ``aws_service__*`` MCP tools keep only the allowed editable keys."""
    prepared = _prepare_tool_configurations(
        [_builtin_retrieve_tool(with_server_fields=True)], kb_association_id="assoc-1"
    )

    assert len(prepared) == 1
    retrieve = prepared[0]
    assert set(retrieve).issubset(wd._ALLOWED_BUILTIN_TOOL_KEYS)
    for stripped_key in ("inputSchema", "outputSchema", "mcpServerConfiguration", "createdTime"):
        assert stripped_key not in retrieve
    assert retrieve["toolName"] == "Retrieve"
    assert retrieve["toolId"] == "aws_service__qconnect_Retrieve"
    assert "instruction" in retrieve


def test_prepare_does_not_strip_non_builtin_tools() -> None:
    """Tools that are not built-in MCP tools are passed through untouched."""
    prepared = _prepare_tool_configurations(
        [_builtin_retrieve_tool(), _return_to_control_tool()], kb_association_id="assoc-1"
    )

    complete = next(tool for tool in prepared if tool["toolId"] == "Complete")
    assert complete["customField"] == "preserve-me"


# --- Requirement 5.6: KB-association remap / drop ----------------------------------


def test_prepare_remaps_retrieve_association_when_kb_present() -> None:
    """The Retrieve override's assistantAssociationIds is remapped to the resolved id."""
    prepared = _prepare_tool_configurations(
        [_builtin_retrieve_tool()], kb_association_id="kb-assoc-9"
    )

    retrieve = prepared[0]
    override = retrieve["overrideInputValues"][0]
    assert override["value"]["constant"]["value"] == json.dumps(["kb-assoc-9"])


def test_prepare_drops_retrieve_tool_when_no_kb() -> None:
    """The Retrieve tool is dropped entirely when no KB association exists."""
    prepared = _prepare_tool_configurations(
        [_builtin_retrieve_tool(), _return_to_control_tool()], kb_association_id=None
    )

    tool_ids = [tool["toolId"] for tool in prepared]
    assert "aws_service__qconnect_Retrieve" not in tool_ids
    assert "Complete" in tool_ids


# --- Requirement 5.3: encryption at rest -------------------------------------------


def test_ensure_assistant_encrypts_with_ssm_kms_key(config: TemplateConfig) -> None:
    """``create_assistant`` is called with the KMS key resolved from SSM."""
    qconnect = mock.MagicMock()
    qconnect.list_assistants.return_value = {"assistantSummaries": []}
    qconnect.create_assistant.return_value = {"assistant": {"assistantId": "asst-new"}}

    with mock.patch.object(wd, "get_client", return_value=qconnect), mock.patch.object(
        wd, "get_ssm_parameter", side_effect=_fake_ssm
    ):
        assistant_id = ensure_assistant(config)

    assert assistant_id == "asst-new"
    qconnect.create_assistant.assert_called_once()
    kwargs = qconnect.create_assistant.call_args.kwargs
    assert kwargs["name"] == "d3c-dev-connect-assistant"
    assert kwargs["serverSideEncryptionConfiguration"] == {"kmsKeyId": _KMS_KEY_ARN}


def test_ensure_assistant_raises_when_kms_key_absent(config: TemplateConfig) -> None:
    """A missing KMS key ARN fails fast and no assistant is created."""
    qconnect = mock.MagicMock()
    qconnect.list_assistants.return_value = {"assistantSummaries": []}

    with mock.patch.object(wd, "get_client", return_value=qconnect), mock.patch.object(
        wd, "get_ssm_parameter", return_value=None
    ):
        with pytest.raises(WisdomDeployError, match="KMS key ARN"):
            ensure_assistant(config)

    qconnect.create_assistant.assert_not_called()


# --- Requirement 5.8: failure cleanup ----------------------------------------------


def test_deploy_does_not_link_connect_when_prompt_fails(config: TemplateConfig) -> None:
    """If prompt creation fails, deploy raises and never links the assistant to Connect."""
    qconnect = mock.MagicMock()
    connect = mock.MagicMock()
    qconnect.list_assistants.return_value = {"assistantSummaries": []}
    qconnect.create_assistant.return_value = {"assistant": {"assistantId": "asst-new"}}
    qconnect.list_ai_prompts.side_effect = _list_ai_prompts_side_effect
    qconnect.get_ai_prompt.return_value = {"aiPrompt": _DEFAULT_PROMPT_DATA}
    qconnect.list_models.return_value = {
        "modelSummaries": [{"modelId": "us.anthropic.claude-3-5-sonnet-20240620-v1:0"}]
    }
    qconnect.create_ai_prompt.side_effect = RuntimeError("boom")

    clients = {"qconnect": qconnect, "connect": connect}

    with mock.patch.object(
        wd, "get_client", side_effect=lambda service, _config: clients[service]
    ), mock.patch.object(wd, "get_ssm_parameter", side_effect=_fake_ssm):
        with pytest.raises(WisdomDeployError, match="prompt"):
            deploy(config, manifest={})

    connect.create_integration_association.assert_not_called()


def test_deploy_associates_connect_before_agent_creation(config: TemplateConfig) -> None:
    """The Connect association precedes agent creation (required by CreateAIAgent).

    Amazon Q in Connect rejects an orchestration agent whose ``connectInstanceArn`` points
    at an instance the assistant is not yet associated with, so the association must happen
    before the agent. This verifies the association is created before the (failing) agent
    step and that the failure still surfaces as a named agent error.
    """
    qconnect = mock.MagicMock()
    connect = mock.MagicMock()
    qconnect.list_assistants.return_value = {"assistantSummaries": []}
    qconnect.create_assistant.return_value = {"assistant": {"assistantId": "asst-new"}}
    qconnect.list_ai_prompts.side_effect = _list_ai_prompts_side_effect
    qconnect.get_ai_prompt.return_value = {"aiPrompt": _DEFAULT_PROMPT_DATA}
    qconnect.list_models.return_value = {
        "modelSummaries": [{"modelId": "us.anthropic.claude-3-5-sonnet-20240620-v1:0"}]
    }
    qconnect.create_ai_prompt.return_value = {"aiPrompt": {"aiPromptId": "p-1"}}
    qconnect.create_ai_prompt_version.return_value = {"versionNumber": 1}
    qconnect.get_assistant.return_value = {
        "assistant": {"assistantArn": "arn:aws:wisdom:us-east-1:123456789012:assistant/asst-new"}
    }
    connect.list_integration_associations.return_value = {"IntegrationAssociationSummaryList": []}
    qconnect.list_ai_agents.side_effect = _list_ai_agents_side_effect
    qconnect.create_ai_agent.side_effect = RuntimeError("boom")

    clients = {"qconnect": qconnect, "connect": connect}

    with mock.patch.object(
        wd, "get_client", side_effect=lambda service, _config: clients[service]
    ), mock.patch.object(wd, "get_ssm_parameter", side_effect=_fake_ssm):
        with pytest.raises(WisdomDeployError, match="agent"):
            deploy(config, manifest={})

    connect.create_integration_association.assert_called_once()


# --- Requirement 12.2: idempotent reuse --------------------------------------------


def test_ensure_assistant_reuses_existing_by_name(config: TemplateConfig) -> None:
    """An existing assistant matched by name is reused without creating a new one."""
    qconnect = mock.MagicMock()
    qconnect.list_assistants.return_value = {
        "assistantSummaries": [
            {"name": "d3c-dev-connect-assistant", "assistantId": "asst-existing"}
        ]
    }

    with mock.patch.object(wd, "get_client", return_value=qconnect), mock.patch.object(
        wd, "get_ssm_parameter", side_effect=_fake_ssm
    ):
        assistant_id = ensure_assistant(config)

    assert assistant_id == "asst-existing"
    qconnect.create_assistant.assert_not_called()


def test_ensure_prompt_reuses_existing_by_name(config: TemplateConfig) -> None:
    """An existing prompt matched by name is reused; only a new version is published."""
    qconnect = mock.MagicMock()
    qconnect.list_ai_prompts.return_value = {
        "aiPromptSummaries": [
            {"name": "d3c-dev-connect-orchestration-prompt", "aiPromptId": "p-existing"}
        ]
    }
    qconnect.create_ai_prompt_version.return_value = {"versionNumber": 4}

    template = {"name": "${PREFIX}-orchestration-prompt"}

    with mock.patch.object(wd, "get_client", return_value=qconnect):
        prompt_ref = ensure_prompt(config, "asst-1", template)

    assert prompt_ref == "p-existing:4"
    qconnect.create_ai_prompt.assert_not_called()
    qconnect.create_ai_prompt_version.assert_called_once()


def test_ensure_agent_reuses_existing_by_name(config: TemplateConfig) -> None:
    """An existing agent matched by name is reused; only a new version is published."""
    qconnect = mock.MagicMock()
    qconnect.list_ai_agents.return_value = {
        "aiAgentSummaries": [
            {
                "name": "d3c-dev-connect-orchestration-agent",
                "aiAgentId": "a-existing",
                "aiAgentArn": "arn:aws:qconnect:us-east-1:123456789012:ai-agent/a-existing",
            }
        ]
    }

    template = wd._load_template(wd._AGENT_TEMPLATE)

    with mock.patch.object(wd, "get_client", return_value=qconnect), mock.patch.object(
        wd, "get_ssm_parameter", side_effect=_fake_ssm
    ):
        agent = ensure_agent(config, "asst-1", "p-1:2", "kb-assoc-1", template)

    assert agent["aiAgentId"] == "a-existing"
    assert agent["aiAgentArn"].endswith("a-existing")
    qconnect.create_ai_agent.assert_not_called()
    qconnect.create_ai_agent_version.assert_called_once()
