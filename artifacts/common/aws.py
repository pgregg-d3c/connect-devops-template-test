"""Shared boto3 client factory and throttling-aware retry helpers.

Every AWS call issued by the artifact deployers flows through this module so that two
invariants hold uniformly: all clients are bound to the single configured region
(``config.region``), eliminating the historical cross-region inconsistency, and every
operation can be wrapped in a bounded exponential-backoff retry that absorbs transient
throttling errors. The retry schedule is fixed by the requirements: an initial delay of
one second, doubling each attempt, capped at thirty seconds per attempt, for a maximum
of five retry attempts. On exhaustion the run is surfaced as a non-zero failure naming
the AWS operation that ran out of retries.

Log output here names operations and AWS error codes only; it never records request or
response values, credentials, or other potentially sensitive material.
"""

from __future__ import annotations

import functools
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, TypeVar

import boto3
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from common.config import TemplateConfig

logger = logging.getLogger(__name__)

INITIAL_BACKOFF_SECONDS: float = 1.0
BACKOFF_MULTIPLIER: float = 2.0
MAX_BACKOFF_SECONDS: float = 30.0
MAX_RETRY_ATTEMPTS: int = 5

THROTTLING_ERROR_CODES: frozenset[str] = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "TooManyRequestsException",
        "RequestLimitExceeded",
        "ProvisionedThroughputExceededException",
    }
)

_PARAMETER_NOT_FOUND_CODE = "ParameterNotFound"

_F = TypeVar("_F", bound=Callable[..., Any])


class RetryExhaustedError(Exception):
    """Raised when a throttled AWS operation exhausts its retry budget.

    The orchestrator treats this exception as a fatal, non-zero failure. Its message
    names the AWS operation that ran out of retries so the cause is identifiable from
    the logs without exposing any request or response values.
    """


def get_client(service: str, config: TemplateConfig) -> Any:
    """Return a boto3 client for ``service`` bound to the configured region.

    Binding every client to ``config.region`` enforces single-region consistency across
    the CDK, Serverless, and Artifact-Deployer layers: no client can silently fall back
    to an ambient or differently configured region.

    Args:
        service: The AWS service name (e.g. ``ssm``, ``connect``, ``qconnect``).
        config: The validated deployment configuration supplying ``region``.

    Returns:
        A boto3 client for the requested service, created in ``config.region``.
    """
    return boto3.client(service, region_name=config.region)


def _is_throttling_error(error: ClientError) -> bool:
    """Return whether a botocore ``ClientError`` represents transient throttling.

    Args:
        error: The botocore client error to classify.

    Returns:
        ``True`` if the error's AWS code is a recognized throttling code; otherwise
        ``False``.
    """
    code = error.response.get("Error", {}).get("Code", "")
    return code in THROTTLING_ERROR_CODES


def _backoff_delay(attempt: int) -> float:
    """Compute the backoff delay for a given zero-based retry attempt.

    The delay is ``INITIAL_BACKOFF_SECONDS * BACKOFF_MULTIPLIER ** attempt``, capped at
    ``MAX_BACKOFF_SECONDS``. Attempt ``0`` yields 1s, attempt ``1`` yields 2s, and so on,
    with every value clamped to 30s.

    Args:
        attempt: The zero-based retry attempt index.

    Returns:
        The delay, in seconds, to sleep before the next attempt.
    """
    delay = INITIAL_BACKOFF_SECONDS * (BACKOFF_MULTIPLIER**attempt)
    return min(delay, MAX_BACKOFF_SECONDS)


def call_with_retry(
    func: Callable[..., Any],
    *args: Any,
    operation: str | None = None,
    **kwargs: Any,
) -> Any:
    """Invoke ``func`` with bounded exponential backoff on throttling errors.

    Transient throttling errors (see :data:`THROTTLING_ERROR_CODES`) trigger a retry
    using exponential backoff: an initial delay of 1 second, doubling each attempt,
    capped at 30 seconds per attempt, for a maximum of 5 retry attempts. Non-throttling
    ``ClientError`` instances and all other exceptions propagate immediately without
    retry. ``time.sleep`` is used for the delay so tests can patch it.

    Args:
        func: The callable to invoke (typically a boto3 client method).
        *args: Positional arguments forwarded to ``func``.
        operation: Human-readable operation name used in logs and the exhaustion error.
            Defaults to the callable's ``__name__`` when not provided.
        **kwargs: Keyword arguments forwarded to ``func``.

    Returns:
        The return value of ``func`` on the first successful attempt.

    Raises:
        RetryExhaustedError: If throttling persists after the maximum retry attempts.
        ClientError: If a non-throttling AWS error occurs.
    """
    op_name = operation or getattr(func, "__name__", "aws_operation")

    for attempt in range(MAX_RETRY_ATTEMPTS + 1):
        try:
            return func(*args, **kwargs)
        except ClientError as error:
            if not _is_throttling_error(error):
                raise
            if attempt >= MAX_RETRY_ATTEMPTS:
                logger.error(
                    "Operation %s exhausted %d retry attempts after throttling.",
                    op_name,
                    MAX_RETRY_ATTEMPTS,
                )
                raise RetryExhaustedError(
                    f"AWS operation {op_name!r} exhausted "
                    f"{MAX_RETRY_ATTEMPTS} retry attempts after repeated throttling."
                ) from error
            delay = _backoff_delay(attempt)
            logger.warning(
                "Operation %s throttled (attempt %d/%d); retrying in %.1fs.",
                op_name,
                attempt + 1,
                MAX_RETRY_ATTEMPTS,
                delay,
            )
            time.sleep(delay)

    raise RetryExhaustedError(
        f"AWS operation {op_name!r} exhausted {MAX_RETRY_ATTEMPTS} retry attempts."
    )


def retry_with_backoff(operation: str | None = None) -> Callable[[_F], _F]:
    """Decorate a function so its calls retry on throttling via :func:`call_with_retry`.

    Args:
        operation: Optional operation name used in logs and the exhaustion error.
            Defaults to the wrapped function's ``__name__``.

    Returns:
        A decorator that wraps the target function with bounded backoff retry.
    """

    def decorator(func: _F) -> _F:
        op_name = operation or func.__name__

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return call_with_retry(func, *args, operation=op_name, **kwargs)

        return wrapper  # type: ignore[return-value]

    return decorator


def get_ssm_parameter(config: TemplateConfig, name: str) -> str | None:
    """Read a published SSM parameter value, returning ``None`` when absent.

    Used to resolve values published by the CDK layer (e.g. the Connect instance id or
    KMS key ARN). The underlying ``get_parameter`` call is wrapped in the throttling-aware
    retry helper so transient throttling is absorbed transparently. A missing parameter
    (``ParameterNotFound``) is treated as a normal, expected condition and returns
    ``None`` rather than raising.

    Args:
        config: The validated deployment configuration supplying the region.
        name: The fully qualified SSM parameter name (e.g. ``/d3c-dev-connect/...``).

    Returns:
        The parameter's string value, or ``None`` if the parameter does not exist.

    Raises:
        RetryExhaustedError: If reading the parameter is throttled past the retry budget.
        ClientError: If a non-throttling AWS error occurs.
    """
    client = get_client("ssm", config)
    try:
        response = call_with_retry(
            client.get_parameter,
            Name=name,
            operation="ssm.get_parameter",
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code", "") == _PARAMETER_NOT_FOUND_CODE:
            return None
        raise
    return response["Parameter"]["Value"]
