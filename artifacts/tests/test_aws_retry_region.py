"""Unit tests for the shared AWS retry/backoff helpers and single-region binding.

These tests exercise ``common.aws`` in isolation: ``time.sleep`` is monkeypatched to
record the backoff schedule without real waiting, and botocore ``ClientError`` instances
simulate throttling and other AWS errors. ``boto3.client`` is patched so ``get_client``
can be asserted against ``config.region`` without contacting AWS.

Validates: Requirements 8.1, 12.4, 12.5
"""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from common import aws
from common.config import TemplateConfig


def _make_config(region: str = "us-east-1") -> TemplateConfig:
    """Build a deterministic configuration bound to a single region.

    Args:
        region: The AWS region to bind into the configuration.

    Returns:
        A frozen :class:`TemplateConfig` with prefix ``d3c-dev-connect``.
    """
    return TemplateConfig(
        client_code="d3c",
        project_name="connect",
        stage="dev",
        region=region,
        account_id="123456789012",
        enable_lex_bot=False,
        enable_knowledge_base=False,
        enable_wisdom_agent=False,
        enable_contact_flows=False,
        lex_locale_id="en_US",
        bedrock_embedding_model_arn="",
    )


def _throttling_error(code: str = "ThrottlingException") -> ClientError:
    """Construct a botocore ``ClientError`` that represents transient throttling.

    Args:
        code: The AWS error code to embed (defaults to a recognized throttling code).

    Returns:
        A :class:`ClientError` whose error code is ``code``.
    """
    return ClientError(
        {"Error": {"Code": code, "Message": "Rate exceeded"}},
        "GetParameter",
    )


def _non_throttling_error(code: str = "AccessDeniedException") -> ClientError:
    """Construct a botocore ``ClientError`` that is not a throttling error.

    Args:
        code: The AWS error code to embed (defaults to a non-throttling code).

    Returns:
        A :class:`ClientError` whose error code is ``code``.
    """
    return ClientError(
        {"Error": {"Code": code, "Message": "Not authorized"}},
        "GetParameter",
    )


class _FlakyCallable:
    """A callable that raises a given error N times, then returns a sentinel value.

    Attributes:
        error: The exception instance raised on the first ``fail_times`` calls.
        fail_times: How many leading invocations raise before success.
        result: The value returned once the failure budget is exhausted.
        call_count: The number of times the callable has been invoked.
    """

    def __init__(self, error: Exception, fail_times: int, result: Any = "ok") -> None:
        self.error = error
        self.fail_times = fail_times
        self.result = result
        self.call_count = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Invoke the callable, failing until the budget is spent then succeeding."""
        self.call_count += 1
        if self.call_count <= self.fail_times:
            raise self.error
        return self.result


@pytest.fixture()
def recorded_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Patch ``common.aws.time.sleep`` to record delays instead of sleeping.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A list that accumulates each delay passed to ``time.sleep``.
    """
    delays: list[float] = []

    def _record(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(aws.time, "sleep", _record)
    return delays


def test_backoff_schedule_doubles_until_success(recorded_sleeps: list[float]) -> None:
    """Throttling that resolves before exhaustion retries on a doubling schedule.

    Validates: Requirements 12.4
    """
    flaky = _FlakyCallable(_throttling_error(), fail_times=aws.MAX_RETRY_ATTEMPTS)

    result = aws.call_with_retry(flaky, operation="ssm.get_parameter")

    assert result == "ok"
    assert recorded_sleeps == [1.0, 2.0, 4.0, 8.0, 16.0]
    assert flaky.call_count == aws.MAX_RETRY_ATTEMPTS + 1


def test_backoff_delay_doubles_and_caps_at_thirty() -> None:
    """The per-attempt delay doubles from 1s and is clamped to the 30s ceiling.

    Validates: Requirements 12.4
    """
    assert aws._backoff_delay(0) == 1.0
    assert aws._backoff_delay(1) == 2.0
    assert aws._backoff_delay(2) == 4.0
    assert aws._backoff_delay(3) == 8.0
    assert aws._backoff_delay(4) == 16.0
    # Attempt 5 would be 32s and attempt 6 would be 64s; both clamp to the 30s cap.
    assert aws._backoff_delay(5) == aws.MAX_BACKOFF_SECONDS == 30.0
    assert aws._backoff_delay(6) == aws.MAX_BACKOFF_SECONDS == 30.0


@pytest.mark.parametrize("code", sorted(aws.THROTTLING_ERROR_CODES))
def test_persistent_throttling_exhausts_retries(
    code: str, recorded_sleeps: list[float]
) -> None:
    """Unresolved throttling raises ``RetryExhaustedError`` naming the operation.

    Validates: Requirements 12.5
    """
    flaky = _FlakyCallable(_throttling_error(code), fail_times=aws.MAX_RETRY_ATTEMPTS + 5)

    with pytest.raises(aws.RetryExhaustedError) as excinfo:
        aws.call_with_retry(flaky, operation="ssm.get_parameter")

    message = str(excinfo.value)
    assert "ssm.get_parameter" in message
    assert str(aws.MAX_RETRY_ATTEMPTS) in message
    # One initial attempt plus exactly MAX_RETRY_ATTEMPTS retries (each preceded by a sleep).
    assert len(recorded_sleeps) == aws.MAX_RETRY_ATTEMPTS
    assert flaky.call_count == aws.MAX_RETRY_ATTEMPTS + 1


def test_non_throttling_client_error_propagates_without_retry(
    recorded_sleeps: list[float],
) -> None:
    """A non-throttling ``ClientError`` propagates immediately with no backoff.

    Validates: Requirements 12.4, 12.5
    """
    flaky = _FlakyCallable(_non_throttling_error(), fail_times=10)

    with pytest.raises(ClientError) as excinfo:
        aws.call_with_retry(flaky, operation="ssm.get_parameter")

    assert excinfo.value.response["Error"]["Code"] == "AccessDeniedException"
    assert recorded_sleeps == []
    assert flaky.call_count == 1


def test_successful_call_returns_value_without_sleeping(
    recorded_sleeps: list[float],
) -> None:
    """A call that succeeds on the first attempt returns its value and never sleeps.

    Validates: Requirements 12.4
    """
    flaky = _FlakyCallable(_throttling_error(), fail_times=0, result="value")

    result = aws.call_with_retry(flaky, "pos-arg", operation="ssm.get_parameter", Key="kw")

    assert result == "value"
    assert recorded_sleeps == []
    assert flaky.call_count == 1


def test_retry_with_backoff_decorator_retries_then_succeeds(
    recorded_sleeps: list[float],
) -> None:
    """The decorator form retries on throttling using the same bounded backoff.

    Validates: Requirements 12.4
    """
    flaky = _FlakyCallable(_throttling_error(), fail_times=2, result="done")

    @aws.retry_with_backoff(operation="connect.describe_instance")
    def operation() -> Any:
        return flaky()

    assert operation() == "done"
    assert recorded_sleeps == [1.0, 2.0]


class _RecordingBoto3:
    """Stand-in for the ``boto3`` module recording ``client`` invocations.

    Attributes:
        calls: A list of ``(service, region_name)`` tuples captured per call.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def client(self, service: str, region_name: str | None = None, **kwargs: Any) -> Any:
        """Record the requested service and region and return a sentinel client."""
        self.calls.append((service, region_name))
        return f"client::{service}::{region_name}"


def test_get_client_binds_to_configured_region(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_client`` creates the boto3 client bound to ``config.region``.

    Validates: Requirements 8.1
    """
    config = _make_config(region="eu-west-2")
    fake_boto3 = _RecordingBoto3()
    monkeypatch.setattr(aws, "boto3", fake_boto3)

    client = aws.get_client("ssm", config)

    assert fake_boto3.calls == [("ssm", "eu-west-2")]
    assert client == "client::ssm::eu-west-2"


class _StubSsmClient:
    """A stub SSM client returning a value or raising ``ParameterNotFound``.

    Attributes:
        value: The parameter value to return, or ``None`` to raise not-found.
    """

    def __init__(self, value: str | None) -> None:
        self.value = value

    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803 - boto3 kwarg name
        """Return a parameter response or raise ``ParameterNotFound`` when absent."""
        if self.value is None:
            raise ClientError(
                {"Error": {"Code": "ParameterNotFound", "Message": "not found"}},
                "GetParameter",
            )
        return {"Parameter": {"Name": Name, "Value": self.value}}


def test_get_ssm_parameter_returns_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_ssm_parameter`` returns the stored value for an existing parameter.

    Validates: Requirements 8.1
    """
    config = _make_config()
    stub = _StubSsmClient(value="i-1234567890abcdef0")
    monkeypatch.setattr(aws, "get_client", lambda service, cfg: stub)

    result = aws.get_ssm_parameter(config, "/d3c-dev-connect/connect-instance-id")

    assert result == "i-1234567890abcdef0"


def test_get_ssm_parameter_returns_none_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``get_ssm_parameter`` returns ``None`` when the parameter does not exist.

    Validates: Requirements 8.1
    """
    config = _make_config()
    stub = _StubSsmClient(value=None)
    monkeypatch.setattr(aws, "get_client", lambda service, cfg: stub)

    result = aws.get_ssm_parameter(config, "/d3c-dev-connect/missing")

    assert result is None
