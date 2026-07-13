"""Property-based tests for conditional artifact fidelity.

Property 2: Conditional fidelity.
For each ``ENABLE_X`` flag, the orchestrator invokes the corresponding conditional
deployer if and only if that flag is truthy. Concretely, ``ENABLE_KNOWLEDGE_BASE``
gates the Knowledge Base deployer, ``ENABLE_WISDOM_AGENT`` gates the Wisdom deployer,
and ``ENABLE_LEX_BOT`` gates the Lex bot deployer. When a flag is falsey its deployer is
never invoked. The contact-flows deployer is gated identically by
``ENABLE_CONTACT_FLOWS`` and is asserted alongside the three required artifacts because
the orchestrator is the single source of truth for all conditional gating.

The orchestrator's ``main()`` is exercised with every AWS seam mocked: configuration is
injected directly, the Connect instance id resolves to a fixed valid UUID, manifest
reads/writes are stubbed, and each deployer's ``deploy`` is a :class:`Mock` returning an
empty result dict. No real AWS calls occur. Generated flag combinations respect the
Lex-requires-Wisdom dependency (``enable_lex_bot`` implies ``enable_wisdom_agent``) so
every configuration is valid and the orchestrator runs to completion.

Validates: Requirements 3.1, 3.2, 4.1, 4.2, 5.1, 5.2
"""

from __future__ import annotations

import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from hypothesis import given, settings
from hypothesis import strategies as st

_ARTIFACTS_ROOT = Path(__file__).resolve().parent.parent
if str(_ARTIFACTS_ROOT) not in sys.path:
    sys.path.insert(0, str(_ARTIFACTS_ROOT))

import deploy_artifacts  # noqa: E402
from common.config import TemplateConfig  # noqa: E402

_VALID_INSTANCE_ID = "12345678-1234-1234-1234-123456789abc"
_EMBEDDING_MODEL_ARN = "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"


def _make_config(
    *,
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> TemplateConfig:
    """Build a valid :class:`TemplateConfig` with the supplied flag values.

    Non-flag fields are populated with valid values so dependency and region validation
    both pass: the region ``us-east-1`` is supported by every conditional service, and a
    Bedrock embedding model ARN is supplied so the Knowledge Base configuration check
    passes whenever the Knowledge Base is enabled.

    Args:
        enable_lex_bot: Value for the Lex bot flag.
        enable_knowledge_base: Value for the Knowledge Base flag.
        enable_wisdom_agent: Value for the Wisdom agent flag.
        enable_contact_flows: Value for the contact flows flag.

    Returns:
        A fully constructed :class:`TemplateConfig`.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="",
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn=_EMBEDDING_MODEL_ARN if enable_knowledge_base else "",
        overrides={},
    )


def _run_orchestrator(config: TemplateConfig) -> dict[str, Mock]:
    """Run the orchestrator with all AWS seams mocked and return the deployer mocks.

    Patches the configuration loader, manifest persistence, and Connect instance
    resolution so no real AWS call occurs, and replaces each conditional deployer's
    ``deploy`` with a :class:`Mock` returning an empty result dict. Asserts the run
    completes successfully (exit code ``0``) for the supplied valid configuration.

    Args:
        config: The validated configuration whose flags drive conditional gating.

    Returns:
        A mapping of artifact name to the :class:`Mock` standing in for that deployer's
        ``deploy`` function.
    """
    kb_mock = Mock(return_value={})
    wisdom_mock = Mock(return_value={})
    lex_mock = Mock(return_value={})
    flows_mock = Mock(return_value={})

    with ExitStack() as stack:
        stack.enter_context(patch.object(deploy_artifacts, "load_config", return_value=config))
        stack.enter_context(patch.object(deploy_artifacts, "read_manifest", return_value={}))
        stack.enter_context(patch.object(deploy_artifacts, "write_manifest"))
        stack.enter_context(
            patch.object(
                deploy_artifacts,
                "resolve_connect_instance_id",
                return_value=_VALID_INSTANCE_ID,
            )
        )
        stack.enter_context(
            patch.object(deploy_artifacts.deploy_knowledge_base, "deploy", kb_mock)
        )
        stack.enter_context(
            patch.object(deploy_artifacts.deploy_wisdom_agent, "deploy", wisdom_mock)
        )
        stack.enter_context(patch.object(deploy_artifacts.deploy_lex_bot, "deploy", lex_mock))
        stack.enter_context(patch.object(deploy_artifacts.deploy_flows, "deploy", flows_mock))

        exit_code = deploy_artifacts.main()

    assert exit_code == 0, f"orchestrator exited non-zero ({exit_code}) for a valid config"

    return {
        "knowledge_base": kb_mock,
        "wisdom": wisdom_mock,
        "lex": lex_mock,
        "flows": flows_mock,
    }


@settings(max_examples=50)
@given(
    enable_lex_bot=st.booleans(),
    enable_knowledge_base=st.booleans(),
    enable_wisdom_agent=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_conditional_deployers_run_iff_flag_truthy(
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> None:
    """Each conditional deployer runs exactly when its flag is truthy (Property 2).

    For an arbitrary boolean combination of the four ``enable_*`` flags -- constrained so
    ``enable_lex_bot`` implies ``enable_wisdom_agent`` to keep the configuration valid --
    the orchestrator invokes the Knowledge Base deployer iff ``ENABLE_KNOWLEDGE_BASE``
    (Req 4.1, 4.2), the Wisdom deployer iff ``ENABLE_WISDOM_AGENT`` (Req 5.1, 5.2), and
    the Lex bot deployer iff ``ENABLE_LEX_BOT`` (Req 3.1, 3.2). The contact-flows deployer
    is gated identically by ``ENABLE_CONTACT_FLOWS``. A deployer whose flag is falsey is
    never invoked.
    """
    wisdom_enabled = enable_wisdom_agent or enable_lex_bot

    config = _make_config(
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=wisdom_enabled,
        enable_contact_flows=enable_contact_flows,
    )

    mocks = _run_orchestrator(config)

    assert mocks["knowledge_base"].called is enable_knowledge_base
    assert mocks["wisdom"].called is wisdom_enabled
    assert mocks["lex"].called is enable_lex_bot
    assert mocks["flows"].called is enable_contact_flows


@settings(max_examples=25)
@given(
    enable_knowledge_base=st.booleans(),
    enable_wisdom_agent=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_lex_disabled_never_runs_lex_deployer(
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> None:
    """When ``ENABLE_LEX_BOT`` is falsey the Lex deployer never runs (Req 3.2)."""
    config = _make_config(
        enable_lex_bot=False,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
    )

    mocks = _run_orchestrator(config)

    assert mocks["lex"].called is False
    assert mocks["knowledge_base"].called is enable_knowledge_base
    assert mocks["wisdom"].called is enable_wisdom_agent


def test_all_flags_false_runs_no_conditional_deployer() -> None:
    """With every conditional flag false, no conditional deployer runs (Req 3.2, 4.2, 5.2)."""
    config = _make_config(
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
    )

    mocks = _run_orchestrator(config)

    assert mocks["knowledge_base"].called is False
    assert mocks["wisdom"].called is False
    assert mocks["lex"].called is False
    assert mocks["flows"].called is False


def test_all_flags_true_runs_every_conditional_deployer() -> None:
    """With every conditional flag true, every conditional deployer runs (Req 3.1, 4.1, 5.1)."""
    config = _make_config(
        enable_lex_bot=True,
        enable_knowledge_base=True,
        enable_wisdom_agent=True,
        enable_contact_flows=True,
    )

    mocks = _run_orchestrator(config)

    assert mocks["knowledge_base"].called is True
    assert mocks["wisdom"].called is True
    assert mocks["lex"].called is True
    assert mocks["flows"].called is True
