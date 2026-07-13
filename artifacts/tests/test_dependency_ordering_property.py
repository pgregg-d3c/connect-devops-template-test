"""Property-based tests for orchestrator dependency ordering.

Property 4: Dependency ordering.
Within any single deployment run, the orchestrator runs the enabled conditional
deployers in the fixed order ``KnowledgeBase -> Wisdom -> Lex -> Flows`` and threads each
prior step's resolved identifiers to its dependents through the shared, in-place-mutated
Stage record of the Manifest. Concretely, for every valid flag combination (where
``ENABLE_LEX_BOT`` implies ``ENABLE_WISDOM_AGENT``):

* the recorded invocation order is always a subsequence of
  ``[KnowledgeBase, Wisdom, Lex, Flows]`` -- so whenever both are enabled, the Knowledge
  Base completes before Wisdom and Wisdom completes before Lex (Req 13.1, 13.2);
* when the Knowledge Base and Wisdom are both enabled, the Wisdom deployer is invoked
  with a Stage record that already contains the Knowledge Base result
  (``knowledgeBaseId``) produced by the Knowledge Base step (Req 13.3);
* when Wisdom and Lex are both enabled, the Lex deployer is invoked with a Stage record
  that already contains the Wisdom result (``assistantId``) (Req 13.4).

The four deployer ``deploy()`` functions are replaced by recording mocks; instance
resolution is patched to a valid UUID and the Manifest path is redirected to a temporary
directory. No real AWS calls occur.

Validates: Requirements 13.1, 13.2, 13.3, 13.4
"""

from __future__ import annotations

import copy
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

import deploy_artifacts
from common.config import TemplateConfig

_REFERENCE_ORDER: tuple[str, ...] = ("KnowledgeBase", "Wisdom", "Lex", "Flows")

_INSTANCE_ID = "00000000-0000-4000-8000-000000000000"
_KNOWLEDGE_BASE_ID = "kb-0123456789"
_ASSISTANT_ID = "11111111-1111-4111-8111-111111111111"


@st.composite
def valid_flag_combinations(draw: st.DrawFn) -> tuple[bool, bool, bool, bool]:
    """Generate a valid combination of the four conditional ``enable_*`` flags.

    Each flag is drawn independently with :func:`hypothesis.strategies.booleans`. The
    only invariant enforced is the documented flag dependency: ``ENABLE_LEX_BOT`` implies
    ``ENABLE_WISDOM_AGENT``. When Lex is drawn truthy with Wisdom falsy, Wisdom is forced
    truthy so the combination is one the orchestrator accepts (it would otherwise be
    rejected by ``validate_dependencies`` before any deployer runs).

    Args:
        draw: The Hypothesis draw callable.

    Returns:
        A ``(enable_knowledge_base, enable_wisdom_agent, enable_lex_bot,
        enable_contact_flows)`` tuple in which Lex being enabled implies Wisdom enabled.
    """
    enable_knowledge_base = draw(st.booleans())
    enable_wisdom_agent = draw(st.booleans())
    enable_lex_bot = draw(st.booleans())
    enable_contact_flows = draw(st.booleans())
    if enable_lex_bot and not enable_wisdom_agent:
        enable_wisdom_agent = True
    return (
        enable_knowledge_base,
        enable_wisdom_agent,
        enable_lex_bot,
        enable_contact_flows,
    )


def _make_config(
    *,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_lex_bot: bool,
    enable_contact_flows: bool,
) -> TemplateConfig:
    """Build a valid :class:`TemplateConfig` for the supplied flag combination.

    The region is ``us-east-1`` (supported by both the Knowledge Base and Wisdom) and a
    non-empty embedding-model ARN is always supplied so the orchestrator's pre-flight
    configuration checks pass for any flag combination.

    Args:
        enable_knowledge_base: Value for the Knowledge Base flag.
        enable_wisdom_agent: Value for the Wisdom agent flag.
        enable_lex_bot: Value for the Lex bot flag.
        enable_contact_flows: Value for the contact flows flag.

    Returns:
        A fully constructed :class:`TemplateConfig`.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="123456789012",
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn=(
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"
        ),
        overrides={},
    )


def _make_recorder(
    name: str,
    result: dict[str, Any],
    order: list[str],
    captured: dict[str, dict[str, Any]],
):
    """Build a deployer ``deploy`` stand-in that records its call.

    The returned callable appends ``name`` to the shared ``order`` list and stores a
    deep copy of the Stage record it was called with into ``captured`` keyed by ``name``.
    The deep copy is essential: the orchestrator mutates the same Stage-record object in
    place after every step, so capturing a reference would observe later mutations rather
    than the state at call time.

    Args:
        name: The deployer name recorded for ordering and capture.
        result: The representative result the stand-in returns.
        order: Shared list that accumulates invocation order.
        captured: Shared mapping that accumulates per-deployer Stage-record snapshots.

    Returns:
        A callable with the ``deploy(config, stage_record)`` signature.
    """

    def _deploy(_config: TemplateConfig, stage_record: dict[str, Any]) -> dict[str, Any]:
        order.append(name)
        captured[name] = copy.deepcopy(stage_record)
        return result

    return _deploy


def _is_subsequence(sequence: list[str], reference: tuple[str, ...]) -> bool:
    """Return whether ``sequence`` is a subsequence of ``reference``.

    Args:
        sequence: The observed invocation order.
        reference: The canonical full order the observed order must respect.

    Returns:
        ``True`` when every element of ``sequence`` appears in ``reference`` in the same
        relative order (gaps allowed).
    """
    iterator: Iterator[str] = iter(reference)
    return all(item in iterator for item in sequence)


@settings(max_examples=100, deadline=None)
@given(flags=valid_flag_combinations())
def test_orchestrator_runs_deployers_in_dependency_order(
    flags: tuple[bool, bool, bool, bool],
) -> None:
    """Enabled deployers run in KB -> Wisdom -> Lex -> Flows order with threaded ids.

    For every valid flag combination, ``deploy_artifacts.main`` invokes only the enabled
    deployers, always in an order that is a subsequence of
    ``[KnowledgeBase, Wisdom, Lex, Flows]`` (Req 13.1, 13.2). When the Knowledge Base and
    Wisdom are both enabled, the Wisdom deployer sees the Knowledge Base result in its
    Stage record (Req 13.3); when Wisdom and Lex are both enabled, the Lex deployer sees
    the Wisdom assistant id in its Stage record (Req 13.4).
    """
    enable_knowledge_base, enable_wisdom_agent, enable_lex_bot, enable_contact_flows = flags

    config = _make_config(
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_lex_bot=enable_lex_bot,
        enable_contact_flows=enable_contact_flows,
    )

    order: list[str] = []
    captured: dict[str, dict[str, Any]] = {}

    kb_deploy = _make_recorder(
        "KnowledgeBase",
        {"knowledgeBaseId": _KNOWLEDGE_BASE_ID, "sourceBucket": "d3c-dev-connect-kb-source"},
        order,
        captured,
    )
    wisdom_deploy = _make_recorder(
        "Wisdom",
        {"assistantId": _ASSISTANT_ID, "aiAgentId": "agent-1"},
        order,
        captured,
    )
    lex_deploy = _make_recorder("Lex", {"botId": "bot-1", "aliasId": "alias-1"}, order, captured)
    flows_deploy = _make_recorder("Flows", {}, order, captured)

    with tempfile.TemporaryDirectory() as tmp_dir:
        manifest_path = Path(tmp_dir) / "manifest.json"
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(deploy_artifacts, "load_config", return_value=config)
            )
            stack.enter_context(
                mock.patch.object(
                    deploy_artifacts,
                    "resolve_connect_instance_id",
                    return_value=_INSTANCE_ID,
                )
            )
            stack.enter_context(
                mock.patch.object(deploy_artifacts, "MANIFEST_PATH", manifest_path)
            )
            stack.enter_context(
                mock.patch.object(deploy_artifacts.deploy_knowledge_base, "deploy", kb_deploy)
            )
            stack.enter_context(
                mock.patch.object(deploy_artifacts.deploy_wisdom_agent, "deploy", wisdom_deploy)
            )
            stack.enter_context(
                mock.patch.object(deploy_artifacts.deploy_lex_bot, "deploy", lex_deploy)
            )
            stack.enter_context(
                mock.patch.object(deploy_artifacts.deploy_flows, "deploy", flows_deploy)
            )

            exit_code = deploy_artifacts.main()

    assert exit_code == 0

    expected_enabled = {
        "KnowledgeBase": enable_knowledge_base,
        "Wisdom": enable_wisdom_agent,
        "Lex": enable_lex_bot,
        "Flows": enable_contact_flows,
    }
    expected_order = [name for name in _REFERENCE_ORDER if expected_enabled[name]]
    assert order == expected_order
    assert _is_subsequence(order, _REFERENCE_ORDER)

    if enable_knowledge_base and enable_wisdom_agent:
        wisdom_stage_record = captured["Wisdom"]
        assert wisdom_stage_record["knowledgeBase"]["knowledgeBaseId"] == _KNOWLEDGE_BASE_ID

    if enable_wisdom_agent and enable_lex_bot:
        lex_stage_record = captured["Lex"]
        assert lex_stage_record["wisdom"]["assistantId"] == _ASSISTANT_ID
