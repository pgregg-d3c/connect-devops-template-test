"""Property-based tests for the mandatory-layer invariant.

Property 1: Mandatory invariant.
For ANY combination of the four ``enable_*`` flags, the mandatory layers are always
present and identical, regardless of the conditional flags:

- The Connect Instance is owned by the CDK layer (``infrastructure/bin/app.ts``), which
  unconditionally instantiates exactly one ``ConnectInstanceStack`` with no ``enable_*``
  gating.
- The Lambda function set is owned by the Serverless layer (``lambdas/serverless.yml``),
  whose function membership contains no ``ENABLE_*`` gating and is exactly
  the agentic Lambda set for every flag combination.
- The orchestrator (``artifacts/deploy_artifacts.py``) gates only the four conditional
  artifacts (Knowledge Base, Wisdom, Lex, contact flows); it never places the Connect
  Instance or the Lambda set behind a flag, and it resolves the Connect instance id
  unconditionally.

These checks are purely structural -- they parse the committed CDK/Serverless source and
inspect the orchestrator pipeline without any AWS calls -- so the test is deterministic.

Validates: Requirements 1.1, 2.1
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

import deploy_artifacts
from common.config import TemplateConfig

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SERVERLESS_YML = _REPO_ROOT / "lambdas" / "serverless.yml"
_CDK_APP_TS = _REPO_ROOT / "infrastructure" / "bin" / "app.ts"

_CONDITIONAL_SECTION_KEYS = {"knowledgeBase", "wisdom", "lexBot", "flows"}
_EXPECTED_LAMBDA_FUNCTIONS = {
    "AgenticAnswerValidation",
    "AgenticQuestionGeneration",
    "AgenticUpdateProfileLanguage",
    "ConnectAssistantUpdateSessionData",
}

_FLAG_TOKEN_PATTERN = re.compile(r"ENABLE_[A-Z_]+", re.IGNORECASE)


def _make_config(
    *,
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> TemplateConfig:
    """Build a valid :class:`TemplateConfig` varying only the four ``enable_*`` flags.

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
        bedrock_embedding_model_arn="",
        overrides={},
    )


def _parse_serverless_function_names(text: str) -> set[str]:
    """Extract the Lambda function logical names from ``serverless.yml`` text.

    Performs an indentation-aware scan of the top-level ``functions:`` block: function
    logical names are the keys indented exactly two spaces directly beneath it. The scan
    stops at the next top-level (column-zero) key.

    Args:
        text: The full contents of ``serverless.yml``.

    Returns:
        The set of function logical names declared under ``functions:``.
    """
    names: set[str] = set()
    in_functions = False
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if re.match(r"^\S", raw_line):
            in_functions = raw_line.startswith("functions:")
            continue
        if in_functions:
            match = re.match(r"^  (\w+):\s*$", raw_line)
            if match:
                names.add(match.group(1))
    return names


def test_serverless_lambda_set_is_flag_independent() -> None:
    """The Serverless Lambda set is fixed and ungated by any flag (Req 2.1).

    The committed ``serverless.yml`` declares exactly the agentic Lambda set and contains
    no ``ENABLE_*`` token, so the function membership cannot vary with any ``enable_*``
    flag combination.
    """
    text = _SERVERLESS_YML.read_text(encoding="utf-8")

    assert not _FLAG_TOKEN_PATTERN.search(text), (
        "serverless.yml must not reference any ENABLE_* flag; the Lambda set is mandatory "
        "and must be identical for every flag combination."
    )

    function_names = _parse_serverless_function_names(text)
    assert function_names == _EXPECTED_LAMBDA_FUNCTIONS
    assert len(function_names) >= 1


def test_cdk_app_instantiates_exactly_one_connect_stack_unconditionally() -> None:
    """The CDK app always builds exactly one Connect Instance with no gating (Req 1.1).

    ``bin/app.ts`` must instantiate ``ConnectInstanceStack`` exactly once and must not
    reference any ``ENABLE_*`` flag, so the Connect Instance is provisioned for every
    flag combination.
    """
    text = _CDK_APP_TS.read_text(encoding="utf-8")

    instantiations = re.findall(r"new\s+ConnectInstanceStack\s*\(", text)
    assert len(instantiations) == 1, (
        "bin/app.ts must instantiate exactly one ConnectInstanceStack regardless of flags."
    )

    assert not _FLAG_TOKEN_PATTERN.search(text), (
        "bin/app.ts must not reference any ENABLE_* flag; the Connect Instance is mandatory."
    )
    assert not re.search(r"\bif\s*\(", text), (
        "ConnectInstanceStack must be created unconditionally, not inside an if block."
    )


@given(
    enable_lex_bot=st.booleans(),
    enable_knowledge_base=st.booleans(),
    enable_wisdom_agent=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_orchestrator_pipeline_gates_only_conditional_artifacts(
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> None:
    """The orchestrator never gates the mandatory layers (Req 1.1, 2.1).

    For every combination of the four flags, the orchestrator pipeline's section keys are
    exactly the four conditional artifacts ``{knowledgeBase, wisdom, lexBot, flows}``. No
    pipeline step represents the Connect Instance or the Lambda set, so neither mandatory
    layer can ever be skipped or altered by a flag combination.
    """
    config = _make_config(
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
    )

    pipeline = deploy_artifacts.build_pipeline(config)
    section_keys = {section_key for _name, section_key, _fn, _enabled in pipeline}
    names = {name for name, _section_key, _fn, _enabled in pipeline}

    assert section_keys == _CONDITIONAL_SECTION_KEYS
    assert not any("connect" in name.lower() for name in names)
    assert not any("lambda" in name.lower() for name in names)


@given(
    enable_lex_bot=st.booleans(),
    enable_knowledge_base=st.booleans(),
    enable_wisdom_agent=st.booleans(),
    enable_contact_flows=st.booleans(),
)
def test_orchestrator_pipeline_section_keys_are_invariant_across_flags(
    enable_lex_bot: bool,
    enable_knowledge_base: bool,
    enable_wisdom_agent: bool,
    enable_contact_flows: bool,
) -> None:
    """The set of pipeline section keys does not change with the flags (Req 1.1, 2.1).

    The flags only toggle the ``enabled`` field of each conditional step; the membership
    of the pipeline (and therefore the absence of any mandatory-layer step) is identical
    for every flag combination.
    """
    config = _make_config(
        enable_lex_bot=enable_lex_bot,
        enable_knowledge_base=enable_knowledge_base,
        enable_wisdom_agent=enable_wisdom_agent,
        enable_contact_flows=enable_contact_flows,
    )

    pipeline = deploy_artifacts.build_pipeline(config)
    section_keys = {section_key for _name, section_key, _fn, _enabled in pipeline}

    assert section_keys == _CONDITIONAL_SECTION_KEYS


def test_orchestrator_resolves_connect_instance_unconditionally() -> None:
    """Connect instance resolution is not gated by any ``enable_*`` flag (Req 1.1).

    ``main`` calls :func:`resolve_connect_instance_id` before building the conditional
    pipeline, and that call is not nested under any ``enable_*`` condition, so the
    mandatory Connect Instance is always resolved irrespective of which conditional
    artifacts are enabled. This guards against a regression that would place instance
    resolution behind a flag.
    """
    assert callable(deploy_artifacts.resolve_connect_instance_id)

    source = inspect.getsource(deploy_artifacts.main)
    resolve_index = source.index("resolve_connect_instance_id(config)")
    pipeline_index = source.index("build_pipeline(config)")
    assert resolve_index < pipeline_index, (
        "main must resolve the Connect instance id before building the conditional pipeline."
    )
