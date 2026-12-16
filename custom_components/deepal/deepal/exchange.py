"""Shared structured exchange events for diagnostics.

Both REST clients emit the same envelope: timestamp, kind, event, client,
method, path and URL, plus the per-event fields. Keeping the envelope here
stops the two clients and the model-archive download from drifting apart.
Each exchange carries a random ``exchange_id`` that correlates its event with
log lines and with the caller's own records.
"""

import secrets
from datetime import UTC, datetime
from typing import Any

import httpx

#: Longest error body copied into an event when it is not JSON.
ERROR_BODY_LIMIT = 2000


def new_exchange_id() -> str:
    """Return a random correlation id for one REST exchange."""
    return secrets.token_hex(8)


def error_body(response: httpx.Response) -> Any:
    """Return an error response body for an exchange event.

    A JSON body is returned parsed, so the key-based capture redaction can
    mask its sensitive fields; anything else is returned as bounded text.
    """
    try:
        return response.json()
    except ValueError:
        return response.text[:ERROR_BODY_LIMIT]


def rest_event(
    event: str,
    client: str,
    *,
    method: str,
    path: str,
    url: str,
    **fields: Any,
) -> dict[str, Any]:
    """Return one REST exchange event with the shared envelope."""
    return {
        "ts": datetime.now(UTC).isoformat(),
        "kind": "rest",
        "event": event,
        "client": client,
        "method": method,
        "path": path,
        "url": url,
        **fields,
    }
