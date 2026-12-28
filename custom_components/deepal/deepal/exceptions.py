"""Custom exceptions for Changan Deepal SDK."""

import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# CA gateway codes that mean the account token must be refreshed before the
# MQTT bootstrap can succeed.
CA_TOKEN_ERROR_CODES = frozenset({"APIGW_-1_7_01_004", "APIGW_1_7_02_001"})


class DeepalError(Exception):
    """Base exception for all Deepal SDK errors."""
    pass


class DeepalAuthError(DeepalError):
    """Raised when authentication or token validation fails."""
    pass


class DeepalAPIError(DeepalError):
    """Raised when the API returns an error response."""

    def __init__(self, message: str, status_code: int | None = None, code: str | int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class DeepalRouteNotFoundError(DeepalAPIError):
    """Raised when the Latin American gateway serves no remote-control route.

    That gateway answers some services with an HTTP 404 that carries no JSON
    envelope, which is not a business rejection of the request. On the control
    PIN status query any HTTP 404 counts.
    """


class DeepalMqttAuthRejected(DeepalAPIError):
    """Raised when the MQTT broker rejects CONNECT for authentication reasons.

    ``reason_code`` is the MQTT 5.0 CONNACK reason code that caused the
    rejection, so callers can decide whether a fresh bootstrap is worth a
    single retry without parsing the message.
    """

    def __init__(self, message: str, reason_code: int):
        super().__init__(message)
        self.reason_code = reason_code


class DeepalConnectionError(DeepalError):
    """Raised when a network or connection error occurs."""
    pass


class DeepalRateLimitError(DeepalAPIError):
    """Raised when the API rate-limits the request."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        code: str | int | None = None,
        retry_after: float | None = None,
    ) -> None:
        """Initialize the error, optionally carrying the gateway's wait."""
        super().__init__(message, status_code=status_code, code=code)
        self.retry_after = retry_after


class DeepalCommandAuthError(DeepalAuthError):
    """Raised when remote-command signing material is rejected."""


class DeepalSessionInvalidated(DeepalAuthError):
    """Raised when the gateway reports an invalidated session token by message.

    A dedicated type so the CA-bootstrap fallbacks can try their alternative
    endpoint for this wording while authentication callers still treat it as a
    `DeepalAuthError`.
    """


class DeepalCommandNotReady(DeepalAuthError):
    """Raised when remote-command prerequisites are missing."""


def parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header, delta-seconds or HTTP-date.

    An HTTP-date resolves to the positive seconds remaining until it. Returns
    ``None`` when the header is missing, not parseable, not finite, negative or
    already in the past.
    """
    if value is None:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except (AttributeError, TypeError, ValueError):
        seconds = _seconds_until_http_date(text)
    if seconds is None or not math.isfinite(seconds):
        return None
    return seconds if seconds > 0 else None


def _seconds_until_http_date(value: str) -> float | None:
    """Return the seconds until an HTTP-date, ``None`` when unparseable."""
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds()
