"""Property-based tests for the contact-flow no-publish guarantee.

Property 9: No-publish.
Every Contact_Flow the deployer creates is created with status ``SAVED`` and the
deployer never publishes or activates any flow. When ``ENABLE_CONTACT_FLOWS`` is not a
truthy value, the deployer imports nothing at all.

Validates: Requirements 16.1, 16.3
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from common.config import TemplateConfig
from flows import deploy_flows

_FORBIDDEN_STATES: frozenset[str] = frozenset({"PUBLISHED", "ACTIVE", "ACTIVATED"})

_SAFE_METHODS: frozenset[str] = frozenset(
    {"get_paginator", "create_contact_flow", "update_contact_flow_content"}
)


class _FakePaginator:
    """Minimal paginator returning a single page of pre-existing flow summaries."""

    def __init__(self, summaries: list[dict[str, str]]) -> None:
        self._summaries = summaries

    def paginate(self, **_kwargs: Any) -> list[dict[str, Any]]:
        """Yield one page mirroring the Connect ``list_contact_flows`` shape."""
        return [{"ContactFlowSummaryList": list(self._summaries)}]


class FakeConnectClient:
    """Recording stand-in for the boto3 Connect client.

    Records every create and update call and flags any other API method (such as a
    publish or activate call) by routing unknown attribute access through
    ``__getattr__``. This lets the tests prove the deployer only ever touches the
    safe, non-publishing surface area.
    """

    def __init__(self, existing: dict[str, str]) -> None:
        self._existing = existing
        self.create_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.other_calls: list[str] = []
        self._id_counter = 0

    def get_paginator(self, name: str) -> _FakePaginator:
        """Return a fake paginator for ``list_contact_flows`` only."""
        if name != "list_contact_flows":
            self.other_calls.append(f"get_paginator:{name}")
        summaries = [{"Name": n, "Id": i} for n, i in self._existing.items()]
        return _FakePaginator(summaries)

    def create_contact_flow(self, **kwargs: Any) -> dict[str, str]:
        """Record a create call and return a freshly minted flow identifier."""
        self.create_calls.append(kwargs)
        self._id_counter += 1
        return {"ContactFlowId": f"new-flow-{self._id_counter}"}

    def update_contact_flow_content(self, **kwargs: Any) -> dict[str, Any]:
        """Record an in-place content update call."""
        self.update_calls.append(kwargs)
        return {}

    def __getattr__(self, name: str) -> Any:
        """Capture any other client method (e.g. a publish/activate call)."""
        if name.startswith("_"):
            raise AttributeError(name)

        def _recorder(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            self.other_calls.append(name)
            return {}

        return _recorder


def _make_config(enable_contact_flows: bool) -> TemplateConfig:
    """Build a minimal TemplateConfig for the flows deployer under test.

    Args:
        enable_contact_flows: Value of the ``ENABLE_CONTACT_FLOWS`` gate.

    Returns:
        A frozen :class:`TemplateConfig` suitable for invoking the deployer.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region="us-east-1",
        account_id="",
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=enable_contact_flows,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
        overrides={},
    )


@st.composite
def flow_specs(draw: st.DrawFn) -> list[dict[str, Any]]:
    """Generate a bounded set of unique-named flow records with pre-existence flags.

    Each record mirrors the output of ``load_flow_templates`` and carries an extra
    ``_pre_exists`` flag the tests use to seed the fake client.

    Args:
        draw: Hypothesis draw callable.

    Returns:
        A list of flow records keyed by unique names.
    """
    names = draw(
        st.lists(
            st.text(
                alphabet=st.characters(min_codepoint=33, max_codepoint=122),
                min_size=1,
                max_size=20,
            ),
            min_size=0,
            max_size=6,
            unique=True,
        )
    )
    flows: list[dict[str, Any]] = []
    for name in names:
        flows.append(
            {
                "name": name,
                "type": draw(st.sampled_from(["CONTACT_FLOW", "CUSTOMER_QUEUE"])),
                "description": draw(st.text(max_size=20)),
                "content": json.dumps({"Version": "2019-10-30", "Actions": []}),
                "_pre_exists": draw(st.booleans()),
            }
        )
    return flows


def _assert_no_publish(client: FakeConnectClient) -> None:
    """Assert the deployer never published, activated, or set a live status (Req 16.3)."""
    assert client.other_calls == [], (
        f"deployer invoked non-publishing-safe APIs: {client.other_calls}"
    )
    for call in client.create_calls + client.update_calls:
        for value in call.values():
            assert str(value).upper() not in _FORBIDDEN_STATES, (
                f"a flow call used a forbidden live status: {call}"
            )


@settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
@given(flows=flow_specs())
def test_enabled_creates_saved_and_never_publishes(flows: list[dict[str, Any]]) -> None:
    """Enabled deploys create every new flow as SAVED and never publish (Req 16.1, 16.3)."""
    existing = {
        f["name"]: f"existing-{idx}"
        for idx, f in enumerate(flows)
        if f["_pre_exists"]
    }
    templates = [{k: v for k, v in f.items() if k != "_pre_exists"} for f in flows]

    config = _make_config(enable_contact_flows=True)
    manifest = {"connectInstanceId": "instance-123"}
    fake = FakeConnectClient(existing)

    with mock.patch.object(deploy_flows, "get_client", return_value=fake), mock.patch.object(
        deploy_flows, "load_flow_templates", return_value=templates
    ):
        resolved = deploy_flows.deploy(config, manifest)

    new_names = [f["name"] for f in flows if not f["_pre_exists"]]
    existing_names = [f["name"] for f in flows if f["_pre_exists"]]

    assert len(fake.create_calls) == len(new_names)
    assert len(fake.update_calls) == len(existing_names)
    for call in fake.create_calls:
        assert call["Status"] == "SAVED"
    for call in fake.update_calls:
        assert "Status" not in call
    _assert_no_publish(fake)
    assert set(resolved) == {f["name"] for f in flows}


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
@given(flows=flow_specs())
def test_disabled_imports_nothing(flows: list[dict[str, Any]]) -> None:
    """A non-truthy ENABLE_CONTACT_FLOWS imports nothing and touches no client (Req 16.1)."""
    existing = {
        f["name"]: f"existing-{idx}"
        for idx, f in enumerate(flows)
        if f["_pre_exists"]
    }
    templates = [{k: v for k, v in f.items() if k != "_pre_exists"} for f in flows]

    config = _make_config(enable_contact_flows=False)
    manifest = {"connectInstanceId": "instance-123"}
    fake = FakeConnectClient(existing)

    with mock.patch.object(deploy_flows, "get_client", return_value=fake), mock.patch.object(
        deploy_flows, "load_flow_templates", return_value=templates
    ):
        resolved = deploy_flows.deploy(config, manifest)

    assert resolved == {}
    assert fake.create_calls == []
    assert fake.update_calls == []
    _assert_no_publish(fake)
