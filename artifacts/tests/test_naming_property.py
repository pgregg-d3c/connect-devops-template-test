"""Property-based tests for D3Clarity naming compliance.

Property 7: Naming compliance.
Every created resource name is built through :func:`resource_name` and therefore always
begins with the configuration prefix ``{client}-{stage}-{project}``. When one or more
name parts are supplied, the resulting name begins with the prefix followed by a single
hyphen and is exactly ``prefix + '-' + '-'.join(parts)``; with no parts the bare prefix
is returned.

Validates: Requirements 10.2
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from common.config import TemplateConfig
from common.naming import resource_name

_STAGES: tuple[str, ...] = ("dev", "prod")

_KEBAB_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789-"


def _kebab_segments() -> st.SearchStrategy[str]:
    """Generate a non-empty, kebab-safe identifier segment.

    Returns:
        A Hypothesis strategy producing lowercase alphanumeric/hyphen strings that are
        non-empty and neither start nor end with a hyphen (mirroring real resource-name
        segments such as ``client_code`` and ``project_name``).
    """
    return st.from_regex(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", fullmatch=True)


@st.composite
def template_configs(draw: st.DrawFn) -> TemplateConfig:
    """Build a :class:`TemplateConfig` with arbitrary valid naming inputs.

    Args:
        draw: Hypothesis draw callable.

    Returns:
        A :class:`TemplateConfig` whose ``client_code``/``project_name`` are kebab-safe
        non-empty strings and whose ``stage`` is one of ``dev`` or ``prod``.
    """
    client_code = draw(_kebab_segments())
    project_name = draw(_kebab_segments())
    stage = draw(st.sampled_from(_STAGES))
    return TemplateConfig(
        client_code=client_code,
        project_name=project_name,
        stage=stage,
        region="us-east-1",
        account_id="",
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
        overrides={},
    )


def _name_parts() -> st.SearchStrategy[list[str]]:
    """Generate a bounded list of non-empty, kebab-safe resource-name parts.

    Returns:
        A Hypothesis strategy producing lists (possibly empty) of non-empty kebab-safe
        segments. Empty parts are excluded so the joined result is unambiguous.
    """
    return st.lists(_kebab_segments(), min_size=0, max_size=6)


@given(template_configs(), _name_parts())
def test_name_always_starts_with_prefix(config: TemplateConfig, parts: list[str]) -> None:
    """For any parts (including none), the name begins with the prefix (Req 10.2)."""
    assert resource_name(config, *parts).startswith(config.prefix)


@given(template_configs(), st.lists(_kebab_segments(), min_size=1, max_size=6))
def test_name_with_parts_starts_with_prefix_hyphen(
    config: TemplateConfig, parts: list[str]
) -> None:
    """With at least one part, the name begins with the prefix plus a hyphen (Req 10.2)."""
    name = resource_name(config, *parts)
    assert name.startswith(f"{config.prefix}-")


@given(template_configs(), _name_parts())
def test_name_equals_expected_join(config: TemplateConfig, parts: list[str]) -> None:
    """The name is the bare prefix with no parts, else ``prefix-`` joined parts (Req 10.2)."""
    name = resource_name(config, *parts)
    if not parts:
        assert name == config.prefix
    else:
        assert name == config.prefix + "-" + "-".join(parts)


@given(template_configs(), _name_parts())
def test_all_parts_appear_in_order(config: TemplateConfig, parts: list[str]) -> None:
    """Every provided part appears, in the order given, within the name (Req 10.2)."""
    name = resource_name(config, *parts)
    search_from = len(config.prefix)
    for part in parts:
        index = name.find(part, search_from)
        assert index >= search_from
        search_from = index + len(part)
